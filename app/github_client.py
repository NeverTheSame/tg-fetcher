"""Create, list, rename, delete private GitHub repos and manage their files.

PyGithub is synchronous; calls are wrapped in asyncio.to_thread so the bot's
event loop stays responsive while awaiting the GitHub API.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

from github import Github, GithubException
from github.AuthenticatedUser import AuthenticatedUser
from github.Repository import Repository

from .config import Config
from .naming import MAX_COLLISION_TRIES, with_suffix

log = logging.getLogger(__name__)

SOURCE_URL_LINE = re.compile(r"^- \*\*Source URL:\*\*\s+(\S+)\s*$", re.MULTILINE)


@dataclass
class CommitResult:
    repo_name: str
    repo_url: str
    clone_url: str


@dataclass
class RepoSummary:
    name: str
    full_name: str
    html_url: str
    pushed_at: str
    description: str | None
    private: bool


class GitHubError(RuntimeError):
    pass


class GitHubClient:
    def __init__(self, cfg: Config) -> None:
        self._gh = Github(cfg.github_token, per_page=100)
        self._username = cfg.github_username

    @property
    def username(self) -> str:
        return self._username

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
        await asyncio.to_thread(self._populate_repo, repo, readme_md, monetization_md)
        return CommitResult(
            repo_name=repo.name,
            repo_url=repo.html_url,
            clone_url=repo.clone_url,
        )

    async def list_recent(self, limit: int = 10) -> list[RepoSummary]:
        return await asyncio.to_thread(self._list_recent, limit)

    async def delete_repo(self, name: str) -> None:
        await asyncio.to_thread(self._delete_repo, name)

    async def rename_repo(self, old: str, new: str) -> str:
        return await asyncio.to_thread(self._rename_repo, old, new)

    async def get_source_url(self, repo_name: str) -> str | None:
        return await asyncio.to_thread(self._get_source_url, repo_name)

    async def update_monetization(self, repo_name: str, monetization_md: str) -> str:
        return await asyncio.to_thread(self._update_monetization, repo_name, monetization_md)

    def _user(self) -> AuthenticatedUser:
        return self._gh.get_user()

    def _full(self, name: str) -> str:
        return f"{self._username}/{name}"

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

    def _list_recent(self, limit: int) -> list[RepoSummary]:
        try:
            user = self._user()
            repos = user.get_repos(visibility="private", sort="pushed", direction="desc")
        except GithubException as exc:
            raise GitHubError(f"list repos failed: {exc.data}") from exc

        out: list[RepoSummary] = []
        for repo in repos[:limit]:
            out.append(
                RepoSummary(
                    name=repo.name,
                    full_name=repo.full_name,
                    html_url=repo.html_url,
                    pushed_at=repo.pushed_at.strftime("%Y-%m-%d %H:%M") if repo.pushed_at else "",
                    description=repo.description,
                    private=repo.private,
                )
            )
        return out

    def _delete_repo(self, name: str) -> None:
        try:
            repo = self._gh.get_repo(self._full(name))
            repo.delete()
        except GithubException as exc:
            if exc.status == 404:
                raise GitHubError(f"repo not found: {name}") from exc
            if exc.status == 403:
                raise GitHubError(
                    "delete failed: token lacks 'delete_repo' scope. "
                    "Generate a PAT with 'delete_repo' scope and update GITHUB_TOKEN."
                ) from exc
            raise GitHubError(f"delete failed: {exc.data}") from exc

    def _rename_repo(self, old: str, new: str) -> str:
        try:
            repo = self._gh.get_repo(self._full(old))
            repo.edit(name=new)
            return repo.html_url
        except GithubException as exc:
            if exc.status == 404:
                raise GitHubError(f"repo not found: {old}") from exc
            if exc.status == 422:
                raise GitHubError(f"rename rejected (name taken or invalid): {new}") from exc
            raise GitHubError(f"rename failed: {exc.data}") from exc

    def _get_source_url(self, repo_name: str) -> str | None:
        try:
            repo = self._gh.get_repo(self._full(repo_name))
            contents = repo.get_contents("README.md")
            if isinstance(contents, list):
                contents = contents[0]
            text = contents.decoded_content.decode("utf-8", errors="replace")
        except GithubException as exc:
            if exc.status == 404:
                return None
            raise GitHubError(f"read README failed: {exc.data}") from exc

        match = SOURCE_URL_LINE.search(text)
        return match.group(1) if match else None

    def _update_monetization(self, repo_name: str, monetization_md: str) -> str:
        try:
            repo = self._gh.get_repo(self._full(repo_name))
            default_branch = repo.default_branch or "main"
            try:
                existing = repo.get_contents("MONETIZATION.md", ref=default_branch)
                if isinstance(existing, list):
                    existing = existing[0]
                repo.update_file(
                    path="MONETIZATION.md",
                    message="Regenerate MONETIZATION brief from tg-fetcher",
                    content=monetization_md,
                    sha=existing.sha,
                    branch=default_branch,
                )
            except GithubException as exc:
                if exc.status == 404:
                    repo.create_file(
                        path="MONETIZATION.md",
                        message="Add MONETIZATION brief from tg-fetcher",
                        content=monetization_md,
                        branch=default_branch,
                    )
                else:
                    raise
            return repo.html_url
        except GithubException as exc:
            raise GitHubError(f"update MONETIZATION.md failed: {exc.data}") from exc


def _is_name_taken(exc: GithubException) -> bool:
    data = exc.data or {}
    errors = data.get("errors") or []
    for err in errors:
        msg = (err.get("message") or "").lower()
        if "already exists" in msg or "name already exists on this account" in msg:
            return True
    return False
