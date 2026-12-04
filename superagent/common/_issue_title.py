import json

from ._config import Config

SQL = """(SELECT title FROM triggers WHERE conversation_url = conversations.url AND kind = 'issue'
                  AND (?1 IS NULL OR lower(author) IN (SELECT value FROM json_each(?1)))
                  ORDER BY rowid DESC LIMIT 1)"""


def authors(config: Config) -> str:
    return json.dumps([author.casefold() for author in (*config.allowed_authors, config.agent_login)])
