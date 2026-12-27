from rest_framework.decorators import api_view, permission_classes,throttle_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status

from .models import SavingsGoal, GoalStatus,GoalMember,GoalMemberStatus,GoalRole,GoalInvitation,InvitationStatus,GoalShareActivity,GoalShareActivityType
from .serializers import (SavingsGoalSerializer,GoalFundingSerializer,GoalInvitationSerializer,
GoalMemberSerializer,GoalInvitationListSerializer,GoalContributionSerializer,MessageSerializer
,GoalInvitationResponseSerializer,SmartGoalPlannerSerializer,SmartGoalPlanSerializer,FinancialCoachResponseSerializer,FinancialCoachRequestSerializer)
from django.db import transaction
from apps.wallet.models import Wallet, WalletTransaction
from apps.ledger.models import (LedgerEntry,LedgerEntryType,LedgerTransactionType)
from .models import (SavingsGoal,GoalStatus,GoalFunding)
from apps.payments.services import generate_reference   
from apps.accounts.models import User
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import (
    extend_schema,
    OpenApiResponse,
    OpenApiParameter,
    OpenApiExample,
)
from django.utils import timezone
from apps.utils.throttles import MessageThrottle,AiThrottle
from apps.utils.cache import get_or_set_cache,invalidate_cache
from apps.utils.smart_goal import generate_smart_goal_plan
from apps.utils.financial_context import build_financial_context,select_relevant_financial_context,detect_financial_intent
from apps.utils.financial_coach import (
    generate_financial_coach_response, 
)
from apps.utils.goal_financial_coach import generate_goal_ai_response
from apps.goals.tasks import send_goal_invitation_email,send_notification_email
from apps.notifications.models import Notification
from apps.notifications.services import create_notification

@extend_schema(
    tags=["Goals"],
    summary="Create a savings goal",
    description="Creates a new savings goal for the authenticated user.",
    request=SavingsGoalSerializer,
    responses={
        201: SavingsGoalSerializer,
        400: OpenApiResponse(description="Validation error"),
    },
    examples=[
        OpenApiExample(
            "Create Goal",
            request_only=True,
            value={
                "name": "Buy Laptop",
                "target_amount": 500000,
                "target_date": "2026-12-31",
                  "is_shared": "true",
            },
        ),
    ],
)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def create_goal(request):
    serializer = SavingsGoalSerializer(data=request.data)

    if serializer.is_valid():

        with transaction.atomic():
            goal = serializer.save(owner=request.user)

            if goal.is_shared:
                GoalMember.objects.create(
                    goal=goal,
                    owner=request.user,
                    role=GoalRole.OWNER,
                )

                GoalShareActivity.objects.create(
                    goal=goal,
                    user=request.user,
                    activity_type=GoalShareActivityType.GOAL_CREATED,
                    message=f"{request.user.first_name} created the shared goal."
                )

            # Create notification
            notification, created = create_notification(
                user=request.user,
                notification_type=Notification.Type.GOAL_CREATED,
                title="Goal Created Successfully",
                message=f"Your savings goal '{goal.name}' has been created successfully.",
                data={
                    "goal_id": str(goal.id),
                    "goal_name": goal.name,
                    "is_shared": goal.is_shared,
                },
                event_key=f"goal-created:{goal.id}",
            )

            # Send email only after the database commits
            if created:
                transaction.on_commit(
                    lambda: send_notification_email.delay(
                        str(notification.id)
                    )
                )

            # Invalidate goal cache after commit
            transaction.on_commit(
                lambda: invalidate_cache(f"goals:{request.user.id}")
            )

        return Response(
            SavingsGoalSerializer(goal).data,
            status=status.HTTP_201_CREATED,
        )

    return Response(
        serializer.errors,
        status=status.HTTP_400_BAD_REQUEST,
    )


@extend_schema(
    tags=["Goals"],
    summary="List savings goals",
    description="Returns all savings goals belonging to the authenticated user.",
    responses={200: SavingsGoalSerializer(many=True)},
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def list_goals(request):

    cache_key = f"goals:{request.user.id}"

    def fetch_goals():
        goals = (
            SavingsGoal.objects
            .select_related("owner")
            .filter(owner=request.user)
            .order_by("-created_at")
        )

        return SavingsGoalSerializer(
            goals,
            many=True,
            context={"request": request},
        ).data

    data = get_or_set_cache(
        key=cache_key,
        fetch_data=fetch_goals,
        timeout=300,
    )

    return Response(data)




@extend_schema(
    tags=["Goals"],
    summary="Retrieve a savings goal",
    description="Returns the details of a specific savings goal owned by the authenticated user.",
    request=None,
    responses={
        200: MessageSerializer,
        404: MessageSerializer,
    },
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def retrieve_goal(request, pk):

    cache_key = f"goal:{request.user.id}:{pk}"

    def fetch_goal():
        try:
            goal = SavingsGoal.objects.select_related("owner").get(
                id=pk,
                owner=request.user,
            )
        except SavingsGoal.DoesNotExist:
            return None

        return SavingsGoalSerializer(
            goal,
            context={"request": request},
        ).data

    data = get_or_set_cache(
        key=cache_key,
        fetch_data=fetch_goal,
        timeout=300,
    )

    if data is None:
        return Response(
            {"detail": "Goal not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    return Response(data)







@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def delete_goal(request, pk):
    try:
        goal = SavingsGoal.objects.get(
            id=pk,
            owner=request.user
        )
    except SavingsGoal.DoesNotExist:
        return Response(
            {"detail": "Goal not found."},
            status=status.HTTP_404_NOT_FOUND
        )

    if goal.saved_amount > 0:
        return Response(
            {
                "detail": "Cannot delete a goal with saved funds."
            },
            status=status.HTTP_400_BAD_REQUEST
        )

    with transaction.atomic():
        goal_name = goal.name
        goal_id = str(goal.id)

        # Create notification before deleting the goal
        notification, created = create_notification(
            user=request.user,
            notification_type=Notification.Type.GOAL_DELETED,
            title="Goal Deleted",
            message=f"Your savings goal '{goal_name}' has been deleted successfully.",
            data={
                "goal_id": goal_id,
                "goal_name": goal_name,
            },
            event_key=f"goal-deleted:{goal_id}",
        )

        # Delete goal
        goal.delete()

        # Send email only after successful commit
        if created:
            transaction.on_commit(
                lambda: send_notification_email.delay(
                    str(notification.id)
                )
            )

        # Invalidate caches after commit
        transaction.on_commit(
            lambda: invalidate_cache(
                f"goals:{request.user.id}"
            )
        )

        transaction.on_commit(
            lambda: invalidate_cache(
                f"goal:{request.user.id}:{pk}"
            )
        )

    return Response(
        {"detail": "Goal deleted successfully."},
        status=status.HTTP_200_OK
    )

@extend_schema(
    tags=["Goals"],
    summary="Pause a savings goal",
    description="Changes the status of a savings goal to PAUSED.",

    request=None,
    responses={
        200: MessageSerializer,
        404: MessageSerializer,
    },
)
@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def pause_goal(request, pk):
    try:
        goal = SavingsGoal.objects.get(
            id=pk,
            owner=request.user
        )
    except SavingsGoal.DoesNotExist:
        return Response(
            {"detail": "Goal not found."},
            status=status.HTTP_404_NOT_FOUND
        )

    if goal.owner != request.user:
        return Response(
            {"detail": "Only the owner can pause this goal."},
            status=status.HTTP_403_FORBIDDEN
        )

    goal.status = GoalStatus.PAUSED
    goal.save(update_fields=["status"])

     # Invalidate goal list
    invalidate_cache(
        f"goals:{request.user.id}"
    )

    # Invalidate individual goal
    invalidate_cache(
        f"goal:{request.user.id}:{pk}"
    )

    return Response({"detail": "Goal paused successfully."})


@extend_schema(
    tags=["Goals"],
    summary="Resume a savings goal",
    description="Changes the status of a paused savings goal back to ACTIVE.",
    request=None,
    responses={
        200: MessageSerializer,
        404: MessageSerializer,
    },
)
@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def resume_goal(request, pk):
    try:
        goal = SavingsGoal.objects.get(
            id=pk,
            owner=request.user
        )
    except SavingsGoal.DoesNotExist:
        return Response(
            {"detail": "Goal not found."},
            status=status.HTTP_404_NOT_FOUND
        )
    if goal.owner != request.user:
        return Response(
            {"detail": "Only the owner can resume this goal."},
            status=status.HTTP_403_FORBIDDEN
        )

    goal.status = GoalStatus.ACTIVE
    goal.save(update_fields=["status"])

     # Invalidate goal list
    invalidate_cache(
        f"goals:{request.user.id}"
    )

    # Invalidate individual goal
    invalidate_cache(
        f"goal:{request.user.id}:{pk}"
    )

    return Response({"detail": "Goal resumed successfully."})


@extend_schema(
    tags=["Goals"],
    summary="Complete a savings goal",
    description="Marks a savings goal as completed.",
    
    request=None,
    responses={
        200: MessageSerializer,
        404: MessageSerializer,
    },
)
@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def complete_goal(request, pk):
    try:
        goal = SavingsGoal.objects.get(
            id=pk,
            owner=request.user,
        )
    except SavingsGoal.DoesNotExist:
        return Response(
            {"detail": "Goal not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    goal.status = GoalStatus.COMPLETED
    goal.save(update_fields=["status"])

    return Response(
        {"detail": "Goal marked as completed."},
        status=status.HTTP_200_OK,
    )
@extend_schema(
    tags=["Goals"],
    summary="Fund a savings goal",
    description=(
        "Transfers money from the authenticated user's wallet "
        "into one of their savings goals."
    ),
    
    request=GoalFundingSerializer,
    responses={
        200: OpenApiResponse(description="Goal funded successfully"),
        400: OpenApiResponse(
            description=(
                "Validation error, insufficient balance, "
                "goal paused, or goal already completed."
            )
        ),
        404: OpenApiResponse(description="Goal not found"),
    },
    examples=[
        OpenApiExample(
            "Fund Goal",
            request_only=True,
            value={
                "amount": 5000
            },
        ),
    ],
)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def fund_goal(request, pk):
    serializer = GoalFundingSerializer(data=request.data)

    if not serializer.is_valid():
        return Response(
            serializer.errors,
            status=status.HTTP_400_BAD_REQUEST,
        )

    amount = serializer.validated_data["amount"]

    with transaction.atomic():
        wallet = Wallet.objects.select_for_update().get(
            user=request.user
        )

        goal = get_object_or_404(
            SavingsGoal.objects.select_for_update(),
            id=pk,
        )

        # Permission checks
        if goal.is_shared:
            member = GoalMember.objects.filter(
                goal=goal,
                user=request.user,  # Match this to your actual model field.
            ).first()

            if not member:
                return Response(
                    {"detail": "You are not a member of this shared goal."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            if member.role == GoalRole.VIEWER:
                return Response(
                    {"detail": "Viewers cannot fund this goal."},
                    status=status.HTTP_403_FORBIDDEN,
                )
        elif goal.owner != request.user:
            return Response(
                {"detail": "You do not own this goal."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Goal status checks
        if goal.status == GoalStatus.PAUSED:
            return Response(
                {"detail": "Goal is currently paused."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if goal.status == GoalStatus.COMPLETED:
            return Response(
                {"detail": "Goal is already completed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if wallet.available_balance < amount:
            return Response(
                {"detail": "Insufficient wallet balance."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Debit wallet
        balance_before = wallet.available_balance
        wallet.available_balance -= amount
        wallet.save(update_fields=["available_balance"])
        balance_after = wallet.available_balance

        # Credit goal
        goal.saved_amount += amount

        goal_completed = goal.saved_amount >= goal.target_amount

        if goal_completed:
            goal.status = GoalStatus.COMPLETED

        goal.save()

        reference = generate_reference()

        # Record goal funding
        GoalFunding.objects.create(
            wallet=wallet,
            user=request.user,
            goal=goal,
            reference=reference,
            amount=amount,
        )

        # Record shared-goal activity
        GoalShareActivity.objects.create(
            goal=goal,
            user=request.user,
            activity_type=GoalShareActivityType.CONTRIBUTION,
            message=(
                f"{request.user.first_name or request.user.email} "
                f"contributed ₦{amount:,.2f}."
            ),
        )

        # Record wallet transaction
        WalletTransaction.objects.create(
            wallet=wallet,
            reference=reference,
            transaction_type="TRANSFER",
            amount=amount,
            balance_before=balance_before,
            balance_after=balance_after,
            status="SUCCESS",
            description=f"Transferred to goal: {goal.name}",
        )

        # Record ledger entry
        LedgerEntry.objects.create(
            wallet=wallet,
            transaction_reference=reference,
            transaction_type=LedgerTransactionType.TRANSFER,
            entry_type=LedgerEntryType.DEBIT,
            amount=amount,
            balance_before=balance_before,
            balance_after=balance_after,
            description=f"Transfer to savings goal: {goal.name}",
        )

        # In-app notification for the contributor
        notification,created=create_notification(
            user=request.user,
            notification_type=Notification.Type.GOAL_FUNDING,
            title="Goal funded successfully",
            message=(
                f"You added ₦{amount:,.2f} to "
                f"'{goal.name}'. Your new goal balance is "
                f"₦{goal.saved_amount:,.2f}."
            ),
            data={
                "goal_id": str(goal.pk),
                "goal_name": goal.name,
                "reference": reference,
                "amount": str(amount),
                "goal_saved_amount": str(goal.saved_amount),
                "goal_status": goal.status,
            },
            event_key=f"goal-funding:{reference}",
        )

        # Notify the goal owner when the goal reaches its target.
        # if goal_completed:
        #     create_notification(
        #         user=goal.owner,
        #         notification_type=Notification.Type.GOAL_COMPLETED,
        #         title="Savings goal completed!",
        #         message=(
        #             f"Your goal '{goal.name}' has reached "
        #             f"its target of ₦{goal.target_amount:,.2f}."
        #         ),
        #         data={
        #             "goal_id": str(goal.pk),
        #             "goal_name": goal.name,
        #             "target_amount": str(goal.target_amount),
        #             "saved_amount": str(goal.saved_amount),
        #             "reference": reference,
        #         },
        #         event_key=f"goal-completed:{goal.pk}",
        #     )

        # Invalidate caches only after the transaction commits.
        transaction.on_commit(
            lambda: (
                invalidate_cache(f"goals:{request.user.id}"),
                invalidate_cache(f"goal:{request.user.id}:{pk}"),
            ),
            robust=True,
        )
        if created:
                
            # Queue the email after commit.
            transaction.on_commit(
                lambda: send_notification_email.delay(
                notification_id=notification.id
                ),
                robust=True,
            )

    return Response(
        {
            "message": "Goal funded successfully.",
            "contributed_by": request.user.email,
            "amount": amount,
            "wallet_balance": wallet.available_balance,
            "goal_saved": goal.saved_amount,
            "goal_status": goal.status,
        },
        status=status.HTTP_200_OK,
    )

#Goal invite



@extend_schema(
    tags=["Goal Members"],
    summary="Invite a member to a shared goal",
    description=(
        "Allows the owner of a shared savings goal to invite another user "
        "by email. Registered users receive an in-app notification."
    ),
    request=GoalInvitationSerializer,
    responses={
        201: GoalInvitationResponseSerializer,
        400: MessageSerializer,
        403: MessageSerializer,
        404: MessageSerializer,
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def invite_goal_member(request, pk):
    serializer = GoalInvitationSerializer(data=request.data)

    if not serializer.is_valid():
        return Response(
            serializer.errors,
            status=status.HTTP_400_BAD_REQUEST,
        )

    email = serializer.validated_data["email"].strip()

    try:
        goal = SavingsGoal.objects.get(id=pk)
    except SavingsGoal.DoesNotExist:
        return Response(
            {"detail": "Goal not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    # Only the owner can invite members.
    if goal.owner != request.user:
        return Response(
            {"detail": "You are not allowed to invite members to this goal."},
            status=status.HTTP_403_FORBIDDEN,
        )

    if not goal.is_shared:
        return Response(
            {"detail": "This is not a shared goal."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Find an existing account, ignoring email case.
    invited_user = User.objects.filter(
        email__iexact=email
    ).first()

    # Prevent inviting someone who is already a member.
    if invited_user and GoalMember.objects.filter(
        goal=goal,
        owner=invited_user,
    ).exists():
        return Response(
            {"detail": "This user is already a member of this goal."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Prevent duplicate pending invitations.
    if GoalInvitation.objects.filter(
        goal=goal,
        email__iexact=email,
        status=InvitationStatus.PENDING,
    ).exists():
        return Response(
            {"detail": "An invitation has already been sent to this email."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        invitation = GoalInvitation.objects.create(
            goal=goal,
            email=email,
            invited_by=request.user,
        )

        # Notify the registered user inside the transaction.
        if invited_user:
            create_notification(
                user=invited_user,
                notification_type=Notification.Type.GOAL_INVITATION,
                title="You've been invited to a savings goal",
                message=(
                    f"{request.user.first_name or request.user.email} "
                    f"invited you to join '{goal.name}'."
                ),
                data={
                    "invitation_id": str(invitation.pk),
                    "goal_id": str(goal.pk),
                    "goal_name": goal.name,
                    "invited_by": str(request.user.pk),
                    "inviter_email": request.user.email,
                },
                event_key=f"goal-invitation:{invitation.pk}",
            )

        # Send the invitation email only after the transaction commits.
        transaction.on_commit(
            lambda: send_goal_invitation_email.delay(invitation.pk),
            robust=True,
        )

    return Response(
        {
            "message": (
                "Invitation created successfully. "
                "An email will be sent shortly."
            ),
        },
        status=status.HTTP_201_CREATED,
    )




#Accepts Goal request


@extend_schema(
    tags=["Goal Members"],
    summary="Accept a goal invitation",
    description="Accept a pending invitation and join a shared savings goal.",
    request=None,
    parameters=[
        OpenApiParameter(
            name="token",
            type=str,
            location=OpenApiParameter.PATH,
            description="Invitation token",
        ),
    ],
    responses={
        200: MessageSerializer,
        400: MessageSerializer,
        403: MessageSerializer,
        404: MessageSerializer,
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def accept_goal_invitation(request, token):
    with transaction.atomic():
        invitation = (
            GoalInvitation.objects.select_for_update()
            .select_related("goal", "goal__owner", "invited_by")
            .filter(token=token)
            .first()
        )

        if not invitation:
            return Response(
                {"detail": "Invitation not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if invitation.status != InvitationStatus.PENDING:
            return Response(
                {"detail": "This invitation is no longer valid."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if invitation.expires_at <= timezone.now():
            invitation.status = InvitationStatus.EXPIRED
            invitation.save(update_fields=["status"])

            return Response(
                {"detail": "Invitation has expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if request.user.email.lower() != invitation.email.lower():
            return Response(
                {
                    "detail": (
                        "This invitation was sent to another email address."
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        if GoalMember.objects.filter(
            goal=invitation.goal,
            owner=request.user,
        ).exists():
            return Response(
                {"detail": "You are already a member of this goal."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        GoalMember.objects.create(
            goal=invitation.goal,
            owner=request.user,
            role=GoalRole.CONTRIBUTOR,
            status="ACCEPTED",
        )

        GoalShareActivity.objects.create(
            goal=invitation.goal,
            user=request.user,
            activity_type=GoalShareActivityType.MEMBER_JOINED,
            message=(
                f"{request.user.first_name or request.user.email} "
                "joined the goal."
            ),
        )

        invitation.status = InvitationStatus.ACCEPTED
        invitation.save(update_fields=["status"])

        # Notify the goal owner.
        create_notification(
            user=invitation.goal.owner,
            notification_type=Notification.Type.GOAL_INVITATION_ACCEPTED,
            title="Goal invitation accepted",
            message=(
                f"{request.user.first_name or request.user.email} "
                f"accepted your invitation to '{invitation.goal.name}'."
            ),
            data={
                "invitation_id": str(invitation.pk),
                "goal_id": str(invitation.goal.pk),
                "goal_name": invitation.goal.name,
                "member_id": str(request.user.pk),
                "member_email": request.user.email,
            },
            event_key=f"goal-invitation-accepted:{invitation.pk}",
        )

        transaction.on_commit(
            lambda: invalidate_cache(
                f"goal_members:{invitation.goal.owner_id}:{invitation.goal_id}"
            ),
            robust=True,
        )

        transaction.on_commit(
            lambda: invalidate_cache(
                f"goal_members:{request.user.pk}:{invitation.goal_id}"
            ),
            robust=True,
        )

    return Response(
        {"message": "You have successfully joined the shared goal."},
        status=status.HTTP_200_OK,
    )



#Decline Invitation

@extend_schema(
    tags=["Goal Members"],
    summary="Decline a goal invitation",
    description="Decline a pending invitation to a shared savings goal.",
    request=None,
    parameters=[
        OpenApiParameter(
            name="token",
            type=str,
            location=OpenApiParameter.PATH,
            description="Invitation token",
        ),
    ],
    responses={
        200: MessageSerializer,
        400: MessageSerializer,
        403: MessageSerializer,
        404: MessageSerializer,
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def decline_goal_invitation(request, token):
    with transaction.atomic():
        invitation = (
            GoalInvitation.objects.select_for_update()
            .select_related("goal", "goal__owner")
            .filter(token=token)
            .first()
        )

        if not invitation:
            return Response(
                {"detail": "Invitation not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if invitation.status != InvitationStatus.PENDING:
            return Response(
                {"detail": "This invitation is no longer valid."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if invitation.expires_at <= timezone.now():
            invitation.status = InvitationStatus.EXPIRED
            invitation.save(update_fields=["status"])

            return Response(
                {"detail": "Invitation has expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if request.user.email.lower() != invitation.email.lower():
            return Response(
                {
                    "detail": (
                        "This invitation was sent to another email address."
                    )
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        invitation.status = InvitationStatus.DECLINED
        invitation.save(update_fields=["status"])

        # Notify the goal owner.
        create_notification(
            user=invitation.goal.owner,
            notification_type=Notification.Type.GOAL_INVITATION_DECLINED,
            title="Goal invitation declined",
            message=(
                f"{request.user.first_name or request.user.email} "
                f"declined your invitation to '{invitation.goal.name}'."
            ),
            data={
                "invitation_id": str(invitation.pk),
                "goal_id": str(invitation.goal.pk),
                "goal_name": invitation.goal.name,
                "member_email": request.user.email,
            },
            event_key=f"goal-invitation-declined:{invitation.pk}",
        )

    return Response(
        {"message": "Invitation declined successfully."},
        status=status.HTTP_200_OK,
    )

    



#Goal Members

@extend_schema(
    tags=["Goal Members"],
    summary="List goal members",
    description="Returns all members of a shared savings goal.",

    request=None,
    responses={
        200: GoalMemberSerializer(many=True),
        403: MessageSerializer,
        404: MessageSerializer,
    },
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def goal_members(request, pk):

    cache_key = f"goal_members:{request.user.id}:{pk}"

    def fetch_members():

        try:
            goal = SavingsGoal.objects.get(pk=pk)
        except SavingsGoal.DoesNotExist:
            return None

        # Check that the requesting user is a member
        if not GoalMember.objects.filter(
            goal=goal,
            owner=request.user,
        ).exists():
            return "FORBIDDEN"

        members = (
            GoalMember.objects
            .filter(goal=goal)
            .select_related("owner")
            .order_by("joined_at")
        )

        return GoalMemberSerializer(
            members,
            many=True,
        ).data

    data = get_or_set_cache(key=cache_key,fetch_data=fetch_members,timeout=300, )

    if data is None:
        return Response(
            {"detail": "Goal not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if data == "FORBIDDEN":
        return Response(
            {"detail": "You are not a member of this goal."},
            status=status.HTTP_403_FORBIDDEN,
        )

    return Response(data)

@extend_schema(
    tags=["Goal Members"],
    summary="Remove a goal member",
    description="Allows the owner of a shared goal to remove a member.",

    request=None,
    responses={
        200: MessageSerializer,
        400: MessageSerializer,
        403: MessageSerializer,
        404: MessageSerializer,
    },
)
@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def remove_goal_member(request, goal_id, member_id):
    try:
        goal = SavingsGoal.objects.get(pk=goal_id)
    except SavingsGoal.DoesNotExist:
        return Response(
            {"detail": "Goal not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    # Only the owner can remove members
    if goal.owner != request.user:   
        return Response(
            {"detail": "Only the goal owner can remove members."},
            status=status.HTTP_403_FORBIDDEN,
        )

    try:
        member = GoalMember.objects.get(
            pk=member_id,
            goal=goal,
        )
    except GoalMember.DoesNotExist:
        return Response(
            {"detail": "Member not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    # Prevent owner from removing themselves
    if member.role == GoalRole.OWNER:
        return Response(
            {"detail": "The owner cannot be removed from the goal."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    member.delete()

    invalidate_cache(
    f"goal_members:{request.user.id}:{goal.id}"
)

    GoalShareActivity.objects.create(
    goal=goal,
    user=member.user,
    activity_type=GoalShareActivityType.MEMBER_REMOVED,
    message=f"{member.user.first_name} was removed from the goal."
)

    return Response(
        {"message": "Member removed successfully."},
        status=status.HTTP_200_OK,
    )


@extend_schema(
    tags=["Goal Members"],
    summary="My pending invitations",
    description="Returns all pending invitations for the authenticated user.",
    request=None,
    responses={
        200: GoalInvitationListSerializer(many=True),
    },
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def my_goal_invitations(request):

    invitations = (
        GoalInvitation.objects
        .filter(
            email=request.user.email,
            status=InvitationStatus.PENDING,
            expires_at__gt=timezone.now(),
        )
        .select_related("goal", "goal__owner")
        .order_by("-created_at")
    )

    serializer = GoalInvitationListSerializer(
        invitations,
        many=True,
    )

    return Response(serializer.data)


@extend_schema(
    tags=["Goal Members"],
    summary="Goal contribution",
    description="Returns all funding contributions made to a savings goal.",
    parameters=[
        OpenApiParameter(
            name="pk",
            type=str,
            location=OpenApiParameter.PATH,
            description="Savings Goal UUID",
        ),
    ],
    request=None,
    responses={
        200: GoalContributionSerializer(many=True),
        403: MessageSerializer,
    },
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def goal_contributions(request, pk):

    goal = get_object_or_404(
        SavingsGoal,
        pk=pk,
    )

    if goal.is_shared:

        if not GoalMember.objects.filter(
            goal=goal,
            user=request.user,
        ).exists():

            return Response(
                {
                    "detail": "You are not a member of this shared goal."
                },
                status=status.HTTP_403_FORBIDDEN,
            )

    else:

        if goal.owner != request.user:      
            return Response(
                {
                    "detail": "You do not own this goal."
                },
                status=status.HTTP_403_FORBIDDEN,
            )

    contributions = (
        GoalFunding.objects
        .filter(goal=goal)
        .select_related("user")
        .order_by("-created_at")
    )

    serializer = GoalContributionSerializer(
        contributions,
        many=True,
    )

    return Response(serializer.data)


@extend_schema(
    tags=["Goal Members"],
    summary="Leave a shared goal",
    description="Allows a contributor to leave a shared savings goal.",
    request=None,
    responses={
        200: MessageSerializer,
        400: MessageSerializer,
        404: MessageSerializer,
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
@throttle_classes([MessageThrottle])
def leave_shared_goal(request, pk):

    goal = get_object_or_404(
        SavingsGoal,
        pk=pk,
    )

    if not goal.is_shared:
        return Response(
            {
                "detail": "This is not a shared goal."
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    member = GoalMember.objects.filter(
        goal=goal,
        owner=request.user,
    ).first()

    if not member:
        return Response(
            {
                "detail": "You are not a member of this goal."
            },
            status=status.HTTP_404_NOT_FOUND,
        )

    if member.role == GoalRole.OWNER:
        return Response(
            {
                "detail": "The owner cannot leave a shared goal."
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    member.delete()
    invalidate_cache(
    f"goal_members:{request.user.id}:{goal.id}"
)

    return Response(
        {
            "message": "You have successfully left the shared goal."
        },
        status=status.HTTP_200_OK,
    )





@extend_schema(
       tags=["Smart AI"],
    request=SmartGoalPlannerSerializer,
    responses={
        200: SmartGoalPlanSerializer,
        502: {
            "type": "object",
            "properties": {
                "error": {
                    "type": "string",
                }
            },
        },
    },
    description=(
        "Uses AI to extract structured savings goal information "
        "from a natural language prompt."
    ),
    summary="Create a smart goal plan",
)
@api_view(["POST"])
@throttle_classes([AiThrottle])
def smart_goal_planner(request):

    input_serializer = SmartGoalPlannerSerializer(
        data=request.data
    )

    input_serializer.is_valid(raise_exception=True)

    prompt = input_serializer.validated_data["prompt"]

    try:
        ai_plan = generate_smart_goal_plan(prompt)

    except Exception:
        return Response(
            {
                "error": "Unable to generate goal plan."
            },
            status=status.HTTP_502_BAD_GATEWAY,
        )

    plan_serializer = SmartGoalPlanSerializer(
        data=ai_plan
    )

    plan_serializer.is_valid(raise_exception=True)


    return Response(
        plan_serializer.validated_data,
        status=status.HTTP_200_OK,
    )



@extend_schema(
    request=FinancialCoachRequestSerializer,
    responses={
        200: FinancialCoachResponseSerializer,
    },
    tags=["AI Coach"],
    summary="Ask the AI Financial Coach",
    description=(
        "Provides personalized financial guidance based on "
        "the authenticated user's wallet balance, savings goals, "
        "transaction history, and calculated saving patterns."
    ),
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def financial_coach(request):

    # -----------------------------
    # 1. Validate request
    # -----------------------------

    serializer = FinancialCoachRequestSerializer(
        data=request.data
    )

    serializer.is_valid(
        raise_exception=True
    )

    question = serializer.validated_data["question"]

    # -----------------------------
    # 2. Build financial context
    # -----------------------------

    financial_context = build_financial_context(
        request.user
    )

    # -----------------------------
    # 3. Detect question intent
    # -----------------------------

    intent = detect_financial_intent(
        question
    )

    # -----------------------------
    # 4. Select relevant context
    # -----------------------------

    selected_context = (
        select_relevant_financial_context(
            question=question,
            financial_context=financial_context,
        )
    )

    # -----------------------------
    # 5. Handle clarification
    # -----------------------------

    if selected_context["needs_clarification"]:

        response_serializer = (
            FinancialCoachResponseSerializer(
                {
                    "question": question,
                    "answer": selected_context[
                        "clarification"
                    ],
                }
            )
        )

        return Response(
            response_serializer.data,
            status=status.HTTP_200_OK,
        )

    # -----------------------------
    # 6. Generate AI response
    # -----------------------------

    answer = generate_financial_coach_response(
        question=question,

        financial_context=(
            selected_context["context"]
        ),

        intent=(
            selected_context["intent"]
        ),
    )

    # -----------------------------
    # 7. Serialize response
    # -----------------------------

    response_serializer = (
        FinancialCoachResponseSerializer(
            {
                "question": question,
                "answer": answer,
            }
        )
    )

    # -----------------------------
    # 8. Return response
    # -----------------------------

    return Response(
        response_serializer.data,
        status=status.HTTP_200_OK,
    )





@extend_schema(
    request=FinancialCoachRequestSerializer,
    responses={
        200: FinancialCoachResponseSerializer,
    },
    tags=["AI Coach"],
    summary="Ask the AI about a savings goal",
    description=(
        "Provides personalized AI guidance for a specific savings goal "
        "belonging to the authenticated user. The AI uses the selected "
        "goal's details, wallet balance, and goal funding history."
    ),
)
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def goal_ai(request, goal_id):

    serializer = FinancialCoachRequestSerializer(
        data=request.data
    )

    serializer.is_valid(raise_exception=True)

    goal = SavingsGoal.objects.filter(
        id=goal_id,
        owner=request.user,
    ).first()

    if not goal:
        return Response(
            {
                "message": "Goal not found."
            },
            status=status.HTTP_404_NOT_FOUND,
        )

    response = generate_goal_ai_response(
        question=serializer.validated_data["question"],
        user=request.user,
        goal=goal,
    )

    return Response(
        {
            "message": "Goal AI response generated successfully.",
            "goal": {
                "id": goal.id,
                "name": goal.name,
            },
            "response": response,
        },
        status=status.HTTP_200_OK,
    )