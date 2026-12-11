from pydantic import BaseModel, Field


class ProjectCreate(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    description: str = Field(min_length=10, max_length=20000)
    tech_stack: str = Field(default="React + FastAPI + MongoDB", max_length=500)
    extra_requirements: str = Field(default="", max_length=10000)
    student_name: str = Field(default="", max_length=200)
    start_build: bool = True


class ProjectUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=2, max_length=200)
    description: str | None = Field(default=None, min_length=10, max_length=20000)
    tech_stack: str | None = Field(default=None, max_length=500)
    extra_requirements: str | None = Field(default=None, max_length=10000)
    student_name: str | None = Field(default=None, max_length=200)


class RunCreate(BaseModel):
    instruction: str = Field(default="", max_length=20000)
    kind: str = Field(default="edit", pattern="^(build|edit)$")


class FileWrite(BaseModel):
    path: str
    content: str
