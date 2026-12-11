from pydantic import BaseModel, Field


class ProjectCreate(BaseModel):
    # Optional: when empty, a title is taken from the start of the description.
    title: str = Field(default="", max_length=200)
    description: str = Field(min_length=10, max_length=20000)
    # Optional: when empty, the AI picks a suitable stack (respecting anything the description mentions).
    tech_stack: str = Field(default="", max_length=500)
    extra_requirements: str = Field(default="", max_length=10000)
    student_name: str = Field(default="", max_length=200)
    start_build: bool = True


class ProjectUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=2, max_length=200)
    description: str | None = Field(default=None, min_length=10, max_length=20000)
    tech_stack: str | None = Field(default=None, max_length=500)
    extra_requirements: str | None = Field(default=None, max_length=10000)
    student_name: str | None = Field(default=None, max_length=200)
    # Architecture notes the AI keeps for future changes; counsellors may correct them.
    agent_notes: str | None = Field(default=None, max_length=6000)


class RunCreate(BaseModel):
    instruction: str = Field(default="", max_length=20000)
    kind: str = Field(default="chat", pattern="^(chat|build|edit|plan|ask)$")
    model: str | None = Field(default=None, max_length=100)
    effort: str | None = Field(default=None, pattern="^(low|medium|high|xhigh|max)?$")  # empty = default
    web: bool = False
    mcp: bool = False
    approved_plan: str = Field(default="", max_length=40000)
    attachment_ids: list[str] = Field(default_factory=list, max_length=20)


class AttachmentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    media_type: str = Field(min_length=3, max_length=100)
    data_base64: str = Field(min_length=1, max_length=15_000_000)
    # "project": part of the brief (sent with builds and first plans); "message": for one change request.
    scope: str = Field(default="message", pattern="^(project|message)$")


class FileWrite(BaseModel):
    path: str
    content: str
