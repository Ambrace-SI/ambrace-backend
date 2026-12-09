"""Delete the caller's own account: their data first, then their Cognito user.

Order (AMBRACE-109):

1. Mark the account deleted, so an old access token is refused from now on
   (see app/db/account_repository.py).
2. Groups they own, through the same path as deleting a group by hand.
3. Their copies in other people's groups: memberships, results, and the class
   insight built from those results.
4. Everything under USER#<uid>, last, because steps 2 and 3 are found from it.
5. Revoke their refresh tokens and delete the Cognito user.
6. Sweep USER#<uid> once more, for a request that was already in flight.

Every step finds its work from what is still stored and treats "already gone"
as done, so a second call, or one after a failure part-way, finishes the job.
Nothing about the person is logged: only counts.
"""

import logging
from typing import Protocol

from app.db.account_repository import AccountRepository
from app.db.assignment_repository import AssignmentRepository
from app.db.group_repository import GroupNotFound, GroupRepository, MemberNotFound
from app.services.group_service import GroupService

logger = logging.getLogger(__name__)


class UserDirectory(Protocol):
    async def sign_out_and_delete(self, username: str) -> None: ...


class AccountService:
    def __init__(
        self,
        accounts: AccountRepository,
        groups: GroupRepository,
        group_service: GroupService,
        assignments: AssignmentRepository,
        directory: UserDirectory,
    ):
        self.accounts = accounts
        self.groups = groups
        self.group_service = group_service
        self.assignments = assignments
        self.directory = directory

    async def delete_account(self, user_id: str, username: str) -> None:
        await self.accounts.mark_deleted(user_id)

        owned = await self.groups.list_owned_group_ids(user_id)
        for group_id in owned:
            try:
                # Also finishes a group whose delete an earlier attempt interrupted.
                await self.group_service.delete_group(user_id, group_id)
            except GroupNotFound:
                # Another deletion running at the same moment got to it first.
                # Before answering 204, make sure what it has not finished yet
                # is gone too; a clash with it is a 503, and the retry finishes.
                await self.groups.delete_group_remains(user_id, group_id)

        # Results stay with the teacher after a student leaves a group, so they
        # are found from the student's completions, not their memberships.
        for membership in await self.groups.list_memberships(user_id):
            try:
                await self.groups.remove_member(membership.group_id, user_id)
            except MemberNotFound:
                # Left already, or the group itself is gone and this roster
                # entry is all that is left of it.
                await self.groups.delete_member_entry(membership.group_id, user_id)
        completions = await self.assignments.list_completions(user_id)
        for completion in completions:
            await self.assignments.delete_student_result(
                completion.group_id, completion.assignment_id, user_id
            )

        keys = await self.accounts.list_user_keys(user_id)
        await self.accounts.delete_items(keys)

        await self.directory.sign_out_and_delete(username)
        # A request that passed the deleted-account check just before step 1
        # (a viva starting or concluding) may have written since the sweep.
        # No new tokens can be issued now, so one more sweep closes that gap.
        await self.accounts.delete_items(await self.accounts.list_user_keys(user_id))
        logger.info(
            "event=account_deleted items=%d groups=%d results=%d",
            len(keys),
            len(owned),
            len(completions),
        )
