"""Create private GitHub repos and commit README + MONETIZATION files.

PyGithub is synchronous; we wrap calls in asyncio.to_thread so the bot's
event loop stays responsive while awaiting the GitHub API.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from github import Github, GithubException
from github.AuthenticatedUser import AuthenticatedUser
from github.Repository import Repository

from .config import Config
from .naming import MAX_COLLISION_TRIES, with_suffix

log = logging.getLogger(__name__)


@dataclass
class CommitResult:
    repo_name: str
    repo_url: str
    clone_url: str


class GitHubError(RuntimeError):
    pass


class GitHubClient:
    def __init__(self, cfg: Config) -> None:
        self._gh = Github(cfg.github_token, per_page=100)
        self._username = cfg.github_username

    async def create_repo_with_files(
        self,
        *,
        base_name: str,
        readme_md: str,
        monetization_md: str,
        description: str,
    ) -> CommitResult:
        repo = await asyncio.to_thread(
            self._create_unique_private_repo, base_name, description
        )
        await asyncio.to_thread(
            self._populate_repo, repo, readme_md, monetization_md
        )
        return CommitResult(
            repo_name=repo.name,
            repo_url=repo.html_url,
            clone_url=repo.clone_url,
        )

    def _user(self) -> AuthenticatedUser:
        return self._gh.get_user()

    def _create_unique_private_repo(self, base: str, description: str) -> Repository:
        user = self._user()
        last_exc: GithubException | None = None
        for n in range(1, MAX_COLLISION_TRIES + 1):
            name = with_suffix(base, n)
            try:
                return user.create_repo(
                    name=name,
                    description=description[:350] if description else "",
                    private=True,
                    auto_init=True,
                    has_issues=True,
                    has_projects=False,
                    has_wiki=False,
                )
            except GithubException as exc:
                last_exc = exc
                if exc.status == 422 and _is_name_taken(exc):
                    log.info("Repo name taken, trying next: %s", name)
                    continue
                raise GitHubError(f"create_repo failed: {exc.data}") from exc
        raise GitHubError(
            f"Could not find unused repo name after {MAX_COLLISION_TRIES} tries: {last_exc}"
        )

    def _populate_repo(
        self,
        repo: Repository,
        readme_md: str,
        monetization_md: str,
    ) -> None:
        default_branch = repo.default_branch or "main"
        try:
            existing_readme = repo.get_contents("README.md", ref=default_branch)
            if isinstance(existing_readme, list):
                existing_readme = existing_readme[0]
            repo.update_file(
                path="README.md",
                message="Add README from tg-fetcher",
                content=readme_md,
                sha=existing_readme.sha,
                branch=default_branch,
            )
        except GithubException as exc:
            if exc.status == 404:
                repo.create_file(
                    path="README.md",
                    message="Add README from tg-fetcher",
                    content=readme_md,
                    branch=default_branch,
                )
            else:
                raise GitHubError(f"update README failed: {exc.data}") from exc

        try:
            repo.create_file(
                path="MONETIZATION.md",
                message="Add MONETIZATION brief from tg-fetcher",
                content=monetization_md,
                branch=default_branch,
            )
        except GithubException as exc:
            raise GitHubError(f"create MONETIZATION.md failed: {exc.data}") from exc


def _is_name_taken(exc: GithubException) -> bool:
    data = exc.data or {}
    errors = data.get("errors") or []
    for err in errors:
        msg = (err.get("message") or "").lower()
        if "already exists" in msg or "name already exists on this account" in msg:
            return True
    return False
