from datetime import datetime
from html.parser import HTMLParser
import re

from markdown_it import MarkdownIt

from .config import Config


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"code", "pre", "blockquote", "script", "style"}:
            self.hidden.append(tag)
        self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in self.hidden:
            del self.hidden[len(self.hidden) - 1 - self.hidden[::-1].index(tag):]
        self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def handle_comment(self, data):
        self.parts.append(" ")


def visible_text(text: str) -> str:
    # Renderizar mantém a semântica de Markdown e HTML antes de excluir código e citações.
    visible = VisibleText()
    visible.feed(MarkdownIt("commonmark").render(text))
    visible.close()
    return "".join(visible.parts)


def has_mention(text: str, login: str) -> bool:
    pattern = rf"(?<![\w@-])@{re.escape(login)}(?![\w-])"
    return re.search(pattern, visible_text(text), re.IGNORECASE) is not None


def decide(event, config: Config, baseline: datetime, *, has_task: bool, has_pr_owner: bool) -> tuple[str, str | None]:
    if event.repository.casefold() != config.repository.casefold():
        return "ignored", "repository"
    if event.author.casefold() == config.agent_login.casefold():
        return "ignored", "self"
    if event.author.casefold() not in {author.casefold() for author in config.allowed_authors}:
        return "ignored", "author"
    mentioned = has_mention(event.title + "\n\n" + event.body, config.agent_login)
    if config.policy in ("explicit", "router") and event.is_pull_request and not has_pr_owner and not mentioned:
        return "ignored", "unowned_pr"
    if config.policy == "explicit" and not has_task and not mentioned:
        return "ignored", "mention"
    if datetime.fromisoformat(event.created_at) <= baseline:
        return "ignored", "baseline"
    if (config.policy == "router" and not has_task and event.kind in ("issue", "comment")
            and not mentioned):
        return "router_pending", None
    return "candidate", None
