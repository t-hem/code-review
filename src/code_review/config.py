import pathlib
import tomllib
from dataclasses import dataclass, field

DATA = pathlib.Path("~/.local/share/code-review").expanduser()
HOME = pathlib.Path("~/.config/code-review").expanduser()


@dataclass(frozen=True)
class Project:
    repo: str
    application: str  # as Relay knows it, to find the contact
    base: str = "master"
    full_weekly: bool = True  # review the whole repository every week, changed or not
    merge: bool = True  # false pauses merging and keeps the reviews
    sandbox: str = ""  # the Switchboard sandbox its reviewers run in. Without one they run as you.
    public: bool = False  # others are meant to install it, so nothing personal belongs in the repository
    install: str = ""  # run in the new clone before each round, in a sandbox that reaches only package sites
    harness: str = "vibe"
    model: str = "glm-5-3"
    beside: tuple[str, ...] = ()  # local repositories that its tests expect next to it; reviewers get a clone
    rules: str = ""  # for the reviewer: how to run the tests, and what to leave alone


@dataclass(frozen=True)
class Config:
    app_id: str
    projects: list[Project]
    trusted: set[str] = field(default_factory=set)
    owner: str = ""  # the person in charge, by Relay name or ID. `load` insists on it.
    external: bool = False  # review other people's pull requests, instead of only announcing them
    external_model: str = "openrouter/z-ai/glm-5.3"
    external_per_day: int = 20  # rounds in all, since anyone can cause one
    data: pathlib.Path = DATA
    port: int = 7810  # for the reviewers
    web_port: int = 7811
    web_hosts: list[str] = field(
        default_factory=lambda: ["127.0.0.1", "localhost"]
    )  # names the page answers to
    poll: float = 20
    weekly: str = "Sun 22:00"  # the full review and the check for forgotten work. Empty turns both off.
    idle_days: int = 14
    hosts: list[str] = field(default_factory=list)  # by SSH name; the check looks for clones there
    account_application: str = "Code Review"  # whose contact hears about the GitHub account
    actions_minutes: int = 500  # in a week, for all repositories. More is reported.
    scheduled: list[str] = field(default_factory=list)  # expected, as "owner/name: workflow"
    gh_host: str = ""  # where `gh` is logged in as someone who may change repository settings
    tools: list[str] = field(default_factory=list)  # programs that `install` commands need, such as uv
    switchboard: str = "http://127.0.0.1:7777"
    relay: str = "http://127.0.0.1:7788"
    channel: str = "#general"
    weekly_channel: str = ""  # for what the weekly run finds. Without one it goes to `channel`.


def load(path: pathlib.Path) -> Config:
    raw = tomllib.loads(path.read_text())
    projects = [Project(**p) for p in raw.pop("project", [])]
    for project in projects:
        names = [
            "code",
            *(pathlib.Path(p).name for p in project.beside),
        ]  # the folders in the reviewer's desk
        if len(set(names)) < len(names):
            raise ValueError(
                f"{project.repo}: `beside` needs folders with different names, and none named code"
            )
        if missing := [p for p in project.beside if not pathlib.Path(p, ".git").exists()]:
            raise ValueError(f"{project.repo}: no git repository at {', '.join(missing)}")
    if not raw.get("owner"):
        raise ValueError("`owner` must be the Relay name of the person in charge")
    if "data" in raw:
        raw["data"] = pathlib.Path(raw["data"]).expanduser()
    return Config(
        **raw | {"app_id": str(raw["app_id"]), "projects": projects, "trusted": set(raw.get("trusted", []))}
    )
