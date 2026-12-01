import re
from datetime import datetime

from ..adapters import Event
from ..common import Config, visible_text


def has_mention(text: str, login: str) -> bool:
    pattern = rf"(?<![\w@-])@{re.escape(login)}(?![\w-])"
    return re.search(pattern, visible_text(text), re.IGNORECASE) is not None


def decide(event: Event, config: Config, baseline: datetime, *, has_task: bool) -> tuple[str, str | None]:
    if event.repository.casefold() != config.repository.casefold():
        return "ignored", "repository"
    if event.author.casefold() == config.agent_login.casefold():
        return "ignored", "self"
    if event.author.casefold() not in {author.casefold() for author in config.allowed_authors}:
        return "ignored", "author"
    mentioned = has_mention(event.title + "\n\n" + event.body, config.agent_login)
    if config.policy in ("explicit", "router") and event.is_pull_request and not has_task and not mentioned:
        return "ignored", "unowned_pr"
    if config.policy == "explicit" and not has_task and not mentioned:
        return "ignored", "mention"
    if datetime.fromisoformat(event.created_at) <= baseline:
        return "ignored", "baseline"
    if config.policy == "router" and not has_task and event.kind in ("issue", "comment") and not mentioned:
        return "router_pending", None
    return "candidate", None
