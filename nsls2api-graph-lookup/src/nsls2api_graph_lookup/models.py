from pydantic import BaseModel


class User(BaseModel):
    """The selected fields of one account. Nothing else from Graph is returned."""

    username: str
    life_number: str | None = None
    email: str | None = None
    display_name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    account_enabled: bool | None = None
