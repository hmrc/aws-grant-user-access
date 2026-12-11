import logging

from typing import Any, Dict, List, Set
from jsonschema.validators import validate
from aws_grant_user_access.src.config.config import Config
from aws_grant_user_access.src.data.exceptions import (
    AwsClientException,
    MissingConfigException,
    SlackNotificationException,
)

from aws_grant_user_access.src.grant_time_window import GrantTimeWindow
from aws_grant_user_access.src.notifier import SlackMessage, SlackMessagePublisher
from aws_grant_user_access.src.policy_manager import PolicyCreator

PERMITTED_ROLES = [
    "engineer",
    "RoleBackupBucketAdmin",
    "RoleTerraformApplier",
    "RoleTerraformProvisioner",
    "RoleBitwardenEmergencyAccess",
    "RoleStacksetAdministrator",
    "RoleSSMAccess",
    "RoleSensitiveShellAccess",
    "RoleCredentialsRotation",
    "RoleInfrastructureAdministrator",
    "RoleKmsAdministrator",
]

ONE_WEEK = 168

SCHEMA = {
    "type": "object",
    "properties": {
        "usernames": {"type": "array", "description": "The AWS IAM username(s) that will be granted access"},
        "role_arn": {
            "type": "string",
            "description": "The role the user will be allowed to access",
            "pattern": f"(?i)({'|'.join(PERMITTED_ROLES)})",
        },
        "approval_in_hours": {
            "type": "number",
            "description": "a number of hours to approve access before it expires",
            "minimum": 0,
            "maximum": ONE_WEEK,
        },
    },
    "required": ["usernames", "role_arn", "approval_in_hours"],
}

config = Config()


def process_event(event: Dict[str, Any], context: Any) -> None:
    logger = Config.configure_logging()
    validate(instance=event, schema=SCHEMA)

    if config.is_dry_run():
        process_dry_run(event)
        return

    non_platform_engineers = filter_non_platform_engineers(event["usernames"])
    if non_platform_engineers:
        logger.info(
            f"The following users are not engineers: {', '.join(non_platform_engineers)}. This request is invalid!"
        )
        return

    time_window = GrantTimeWindow(hours=event["approval_in_hours"])
    policy_creator = PolicyCreator(config.get_iam_client())
    policy_creator.detach_expired_policies_from_users(current_time=time_window.start_time)
    policy_creator.delete_expired_policies(current_time=time_window.start_time)

    granted_users: List[str] = []

    for user in event["usernames"]:
        try:
            policy_creator.grant_access(
                role_arn=event["role_arn"],
                username=user,
                start_time=time_window.start_time,
                end_time=time_window.end_time,
            )
            granted_users.append(user)
        except AwsClientException as ex:
            logger.error(f"failed to grant access to {event['role_arn']} for {user}: {ex}")

    if not granted_users:
        return

    logger.info(f"Access to {event['role_arn']} granted to {granted_users} for {event['approval_in_hours']} hours")

    publish_slack_message(
        message=SlackMessage(
            role_arn=event["role_arn"],
            usernames=granted_users,
            hours=int(event["approval_in_hours"]),
            time_window=time_window,
        )
    )


def process_dry_run(event: Dict[str, Any]) -> None:
    time_window = GrantTimeWindow(hours=event["approval_in_hours"])
    PolicyCreator(config.get_iam_client()).find_expired_policies(current_time=time_window.start_time)

    logging.getLogger(__name__).info(
        f"DRY RUN: access to {event['role_arn']} granted to {event['usernames']} "
        f"for {event['approval_in_hours']} hours (no IAM changes made)"
    )

    publish_slack_message(
        message=SlackMessage(
            role_arn=event["role_arn"],
            usernames=event["usernames"],
            hours=int(event["approval_in_hours"]),
            time_window=time_window,
            dry_run=True,
        )
    )


def publish_slack_message(message: SlackMessage) -> None:
    try:
        channels = config.get_slack_channels()
        slack_client = config.get_slack_client()
    except MissingConfigException:
        return

    try:
        SlackMessagePublisher(slack_client).publish_slack_message(channels=channels, message=message)
    except SlackNotificationException as ex:
        logging.getLogger(__name__).warning(f"failed to publish slack message: {ex}")


def is_a_platform_engineer(username: str) -> bool:
    iam_client = config.get_iam_client()
    try:
        groups = [grp["GroupName"] for grp in iam_client.list_groups_for_user(user_name=username)["Groups"]]
    except AwsClientException as ex:
        logging.getLogger(__name__).warning(f"failed to verify group membership for {username}: {ex}")
        return False

    return (
        len([e for e in groups if "engineer" in e.lower()]) > 0
        and len([po for po in groups if "platform_owner" in po.lower()]) == 0
    )


def filter_non_platform_engineers(usernames: List[str]) -> Set[str]:
    platform_engineers = filter(is_a_platform_engineer, usernames)
    return set(usernames) - set(platform_engineers)
