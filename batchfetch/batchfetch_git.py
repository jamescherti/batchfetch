#!/usr/bin/env python3
#
# Copyright (C) 2024-2026 James Cherti
# URL: https://github.com/jamescherti/batchfetch
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more
# details.
#
# You should have received a copy of the GNU General Public License along with
# this program. If not, see <https://www.gnu.org/licenses/>.
#
"""Clone and update Git repositories."""

from __future__ import annotations

import contextlib
import logging
import re
import shutil
import subprocess
import textwrap
from pathlib import Path, PurePosixPath
from typing import Any, cast

from schema import Optional, Or

from .batchfetch_base import BatchFetchError, TaskBatchFetch
from .helpers import run_simple

logger = logging.getLogger(__name__)

# Typed as list[Any] because the schema library's Or() accepts literal
# values at runtime, but its inline annotations only allow callables.
GIT_UPDATE_STRATEGIES: list[Any] = ["merge", "rebase", "reset"]


class GitRevisionDoesNotExistError(Exception):
    """The Git revision does not exist."""


class GitRemoteError(Exception):
    """The git remote does not exist."""


class BatchFetchGit(TaskBatchFetch):
    """Clone or update a Git repository."""

    def __init__(self, data: dict[str, Any], options: dict[str, Any]) -> None:
        """Initialize the Git batchfetch task."""
        self._git_fetch_origin_done = False

        self.branch_commit_ref: str | None = None

        super().__init__(data=data, options=options)
        self.env["GIT_TERMINAL_PROMPT"] = "0"
        self.env["GIT_PAGER"] = ""
        self.main_key = "git"

        # Schema
        self.task_schema.update(
            {
                # Local options
                self.main_key: str,
                Optional("revision"): str,
                Optional("remote"): {Optional(str): str},
                # Same as global options
                Optional("git_clone_args"): [str],
                Optional("git_merge_args"): [str],
                Optional("git_update"): bool,
                Optional("git_update_strategy"): Or(*GIT_UPDATE_STRATEGIES),
            }
        )

        self.global_options_schema.update(
            {
                # Global options
                Optional("git_clone_args"): [str],
                Optional("git_merge_args"): [str],
                Optional("git_update"): bool,
                Optional("git_update_strategy"): Or(*GIT_UPDATE_STRATEGIES),
            }
        )

        # Data
        # Apply defaults only to options the caller omitted.
        self.global_options_values.setdefault("git_clone_args", [])
        self.global_options_values.setdefault("git_merge_args", [])
        self.global_options_values.setdefault("git_update", True)

        self.task_default_values.update(
            {
                self.main_key: "",
                "revision": "",
                "delete": False,
                "remote": {},
            }
        )

        self.git_local_dir = Path(cast("str", self["path"]))
        self.current_branch: str | None = None
        self.current_commit_ref: str | None = None

    def _initialize_data(self) -> None:
        """Initialize and parse the repository path data."""
        if self._values_initialized:
            return

        super()._initialize_data()

        self.values[self.main_key] = self.values[self.main_key].rstrip("/")

        if "path" not in self.values:
            path = PurePosixPath(self.values[self.main_key]).name
            # Remove .git from the file name
            path = path.removesuffix(".git")
            self.values["path"] = path

    def _get_update_type(self, *, is_clone: bool) -> str:
        """Return the operation label for this task's output header."""
        if self["delete"]:
            return "DELETE"
        if is_clone:
            return "CLONE"
        return "UPDATE"

    def update(self) -> dict[str, Any]:
        """Clone or update a Git repository."""
        super().update()

        is_clone = False
        if not self.git_local_dir.exists():
            is_clone = True

        # Result (string)
        update_type = self._get_update_type(is_clone=is_clone)

        self.add_output(
            f"[GIT {update_type}] {self[self.main_key]}"
            + (f" (Ref: {self['revision']})" if self["revision"] else "")
            + "\n"
        )

        # pylint: disable=too-many-try-statements
        try:
            # Delete
            if self["delete"]:
                self._repo_delete()
            else:
                # Clone
                if is_clone:
                    self._repo_clone()

                # Update
                self._verify_git_repo()

                if self["git_update"] or is_clone:
                    # Pre exec
                    self._update_current_branch_name()

                    if (
                        not is_clone
                        and self["revision"]
                        and self._matches_revision(cast("str", self["revision"]))
                    ):
                        self.add_output(self.indent_spaces + "[INFO] Nothing to do.\n")
                        return self.values

                    self._repo_fix_remote_origin()
                    self._repo_fix_remotes()
                elif not is_clone:
                    self.add_output(
                        self.indent_spaces + "[INFO] git_update is False. Skipping "
                        "repository updates.\n"
                    )

                self._exec_before(cwd=self.git_local_dir)

                if self["git_update"] or is_clone:
                    if not self["revision"]:
                        self._resolve_default_revision()

                    git_fetch_done = False
                    if not is_clone:
                        git_fetch_done = self._repo_fetch()

                    self._repo_fix_branch()

                    if (
                        self["git_update"]
                        and git_fetch_done
                        and self._revision_branch_ref(cast("str", self["revision"]))
                    ):
                        self._update_current_branch_name()
                        self._git_apply_update_strategy()

                self._exec_after(cwd=self.git_local_dir)
        except BatchFetchError as err:
            self.set_error(error=True)
            self.add_output(self.indent_spaces + "[ERROR] " + str(err) + "\n")
        except subprocess.CalledProcessError as err:
            self.set_error(error=True)
            self.add_output(self.indent_spaces + "[ERROR] " + str(err) + "\n")
            self.add_output(
                self.indent_spaces
                + textwrap.indent(err.stdout, " " * self.indent)
                + "\n"
                + textwrap.indent(err.stderr, " " * self.indent)
            )

        if not self.is_error() and not self.is_changed():
            self.add_output(self.indent_spaces + "[INFO] Nothing to do.\n")

        return self.values

    def _resolve_default_revision(self) -> None:
        """Resolve the default origin branch and store it as the revision.

        Raises:
            BatchFetchError: If the default origin branch cannot be
                determined.
        """
        # Synchronize the local origin/HEAD with the remote repository
        self._run(
            ["git", "remote", "set-head", "origin", "-a"],
            cwd=self.git_local_dir,
        )

        # Attempt to read the default branch from local origin/HEAD
        sym_ref = self._run_get_firstline(
            ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"]
        ).strip()
        if sym_ref.startswith("origin/"):
            self.values["revision"] = sym_ref.split("origin/", 1)[1]

        revision = cast("str", self["revision"])
        if not revision:
            raise BatchFetchError("Unable to determine the default origin branch")

        self.add_output(
            self.indent_spaces
            + "[INFO] Default revision resolved to: '"
            + revision
            + "'\n"
        )

    def _run_get_firstline(self, cmd: list[str] | str) -> str:
        """Run a command and return the first line of standard output."""
        stdout, _ = self._run(cmd=cmd)
        try:
            return stdout[0]
        except IndexError:
            return ""

    def _verify_git_repo(self) -> None:
        """Verify that git_local_dir is the top-level of a Git repository."""
        if not self.git_local_dir.is_dir():
            raise BatchFetchError(
                f"The path '{self.git_local_dir}' is not a directory."
            )

        if not self.git_local_dir.joinpath(".git").is_dir():
            raise BatchFetchError(
                f"The directory '{self.git_local_dir}' does not contain a "
                "'.git' directory."
            )

        try:
            stdout, _ = self._run(
                ["git", "rev-parse", "--show-toplevel"], cwd=self.git_local_dir
            )
            top_level = Path(stdout[0].strip())
        except (subprocess.CalledProcessError, IndexError) as err:
            raise BatchFetchError(
                f"The directory '{self.git_local_dir}' is not a Git repository."
            ) from err

        try:
            is_same_dir = self.git_local_dir.samefile(top_level)
        except OSError as err:
            raise BatchFetchError(
                f"Failed to compare '{self.git_local_dir}' with Git top-level "
                f"'{top_level}': {err}"
            ) from err

        if not is_same_dir:
            raise BatchFetchError(
                f"The directory '{self.git_local_dir}' is not the top-level "
                f"of a Git repository (top-level: '{top_level}')."
            )

    def _run(
        self,
        cmd: list[str] | str,
        cwd: Path | str | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[list[str], list[str]]:
        """Execute a command and return stdout and stderr.

        Executes a command and returns stdout and stderr as separate lists of
        strings.

        :param cmd: Command to be executed. Can be a list or a string.
        :param cwd: Current working directory.
        :param env: Environment variables.
        :return: Tuple containing two lists: stdout lines and stderr lines.
        """
        if cwd is None:
            cwd = self.git_local_dir
        if env is None:
            env = self.env
        return run_simple(cmd=cmd, cwd=cwd, env=env)

    def _get_upstream_branch(self) -> str:
        """Return the upstream tracking branch for the current branch."""
        if not self.current_branch:
            raise BatchFetchError(
                "Not currently on any branch. Cannot determine upstream."
            )

        try:
            stdout, _ = self._run(
                [
                    "git",
                    "rev-parse",
                    "--abbrev-ref",
                    f"{self.current_branch}@{{upstream}}",
                ]
            )
            # TODO: Don't repeat strip 2 times
            if stdout and stdout[0].strip():
                return stdout[0].strip()
        except subprocess.CalledProcessError as err:
            raise BatchFetchError(
                "No upstream tracking branch found "
                f"for '{self.current_branch}'. "
                "Please configure an upstream branch before updating."
            ) from err

        raise BatchFetchError(
            f"Failed to parse upstream tracking branch for '{self.current_branch}'."
        )

    def _git_ref(self, cwd: Path | None = None) -> str:
        """Get the commit revision of HEAD.

        A detached HEAD also resolves to its checked-out commit.
        """
        cmd = ["git", "show-ref", "--head", "--verify", "HEAD"]
        try:
            stdout, _ = self._run(cmd, cwd=cwd)
            output = stdout[0].split(" ")[0]
        except IndexError:
            return ""
        return output

    def _update_current_branch_name(self) -> None:
        """Update instance variables with the current branch and commit."""
        try:
            # This returns the branch name
            stdout, _ = self._run(["git", "symbolic-ref", "HEAD"])
            self.current_branch = stdout[0].removeprefix("refs/heads/")
        except (IndexError, subprocess.CalledProcessError):
            # Not a symbolic ref
            self.current_branch = None

        if self.current_branch and self["revision"]:
            with contextlib.suppress(GitRevisionDoesNotExistError):
                # If the tag is annotated, it points to a tag object, not
                # directly to a commit. You need to resolve it to the
                # commit it points to. Using `git rev-parse
                # <tagname>^{commit}` allows getting the right revision.
                commit_ref = self._git_rev_parse_verify(
                    cast("str", self["revision"]) + "^{commit}"
                )[0]
                self.branch_commit_ref = commit_ref.strip()

    def _repo_delete(self) -> None:
        """Delete the local Git repository directory safely."""
        if not self.git_local_dir.exists():
            self.add_output(self.indent_spaces + "[INFO] Already deleted\n")
        elif not self.git_local_dir.joinpath(".git").is_dir():
            self.add_output(
                self.indent_spaces
                + f"# Cannot be deleted because '{self.git_local_dir}' is "
                "not a Git repository\n"
            )
            self.set_error(error=True)
        else:
            shutil.rmtree(str(self.git_local_dir))
            self.add_output(
                self.indent_spaces + f"[INFO] Deleted: '{self.git_local_dir}'"
            )
            self.set_changed(changed=True)

    def _repo_clone(self) -> None:
        """Execute git clone for the task repository."""
        git_clone_args = cast("list[str]", self["git_clone_args"])
        # git_clone_args += ["--recurse-submodules"]

        cmd = [
            "git",
            "clone",
            *git_clone_args,
            cast("str", self[self.main_key]),
            str(self.git_local_dir),
        ]
        self._run(cmd, cwd=".")
        self.set_changed(changed=True)

    def _repo_fetch(self) -> bool:
        """Fetch the remote repository and determine if an update is needed."""
        # Merge
        do_git_fetch = self["git_update"]

        try:
            # Check if the revision such as
            _, _ = self._run(["git", "cat-file", "-e", cast("str", self["revision"])])
        except subprocess.CalledProcessError as err:
            logger.debug("Ignoring subprocess error checking cat-file: %s", err)
            do_git_fetch = True
            self.add_output(
                self.indent_spaces
                + "[INFO] Git fetch origin reason: "
                + f"The revision does not exist: {self['revision']}"
                + "\n"
            )

        # The revision exists, but if it a branch, git pull anyway
        if not do_git_fetch:
            try:
                # Check if the branch is a tag or a branch
                cmd = [
                    "git",
                    "show-ref",
                    "--verify",
                    "--quiet",
                    f"refs/heads/{self['revision']}",
                ]
                self._run(cmd)
                self.add_output(
                    self.indent_spaces
                    + "[INFO] Git fetch origin reason: "
                    + f"{self['revision']} is a branch, not a tag"
                    + "\n"
                )
                do_git_fetch = True
            except subprocess.CalledProcessError as err:
                logger.debug(
                    "Ignoring subprocess error checking show-ref: %s",
                    err,
                )

        if not do_git_fetch:
            self.add_output(self.indent_spaces + "[INFO] git fetch ignored\n")
            return False

        # Fetch
        self._git_fetch_origin()
        return True

    def _is_working_tree_clean(self) -> bool:
        """Return True if the git working tree is clean."""
        try:
            stdout, _ = self._run(["git", "status", "--porcelain"])
            return len(stdout) == 0
        except subprocess.CalledProcessError:
            return False

    def _git_apply_update_strategy(self) -> bool:
        """Merge, rebase, or reset local branches according to the strategy."""
        git_updated = False

        # Merge, Rebase, or Reset
        real_branch = self._git_is_local_branch("HEAD")
        if real_branch and self.current_branch:
            # TODO: only merge when difference from upstream
            commit_ref_head = self._git_ref(cwd=self.git_local_dir)

            try:
                strategy = self["git_update_strategy"]
            except KeyError:
                strategy = "merge"

            if strategy in {"rebase", "reset"} and not self._is_working_tree_clean():
                raise BatchFetchError(
                    f"Working tree is not clean. Aborting {strategy} to "
                    "prevent data loss."
                )

            # Retrieve upstream branch or raise exception if not found
            upstream_branch = self._get_upstream_branch()

            self.add_output(
                self.indent_spaces
                + f"[INFO] Applying update strategy: {strategy} from "
                f"{upstream_branch}\n"
            )

            if strategy == "rebase":
                self._run(["git", "rebase", upstream_branch])
            elif strategy == "reset":
                self._run(["git", "reset", "--hard", upstream_branch])
            else:
                self._run(
                    [
                        "git",
                        "merge",
                        *cast("list[str]", self["git_merge_args"]),
                        upstream_branch,
                    ]
                )

            git_ref_after_update = self._git_ref(cwd=self.git_local_dir)
            if commit_ref_head != git_ref_after_update:
                git_updated = True
                self.set_changed(changed=True)
                stdout, _ = self._run(
                    [
                        "git",
                        "log",
                        "--pretty=format:%h %ad %s [%cn]",
                        "--decorate",
                        "--date=short",
                        f"{commit_ref_head}..{git_ref_after_update}",
                    ]
                )
                if stdout:
                    self.add_output(self.indent_spaces + "[INFO] Updated commits:\n")
                    for line in stdout:
                        self.add_output(self.indent_spaces + "  " + line + "\n")

        return git_updated

    def _git_get_remote_url(self, remote_name: str = "origin") -> str:
        """Retrieve the configured url for the given remote name."""
        origin_url = ""
        try:
            stdout, _ = self._run(["git", "config", f"remote.{remote_name}.url"])
            origin_url = stdout[0]
        except (subprocess.CalledProcessError, IndexError) as err:
            raise GitRemoteError(
                f"Failed to get the Git remote url: {remote_name}"
            ) from err

        return origin_url

    def _git_set_remote_url(self, url: str, remote_name: str = "origin") -> str:
        """Reconfigure or add a Git remote with a new target url."""
        # Keep existing fetch refspecs, tracking branches, and push URLs.
        try:
            remotes, _ = self._run(["git", "remote"])
            action = "set-url" if remote_name in remotes else "add"
            self._run(["git", "remote", action, "--", remote_name, url])
        except subprocess.CalledProcessError as err:
            raise GitRemoteError(
                f"Failed to modify the Git remote url: {remote_name}"
            ) from err
        return url

    def _git_is_local_branch(self, branch: str) -> bool:
        """Return True if it is a local branch that exists."""
        try:
            stdout, _ = self._run(["git", "rev-parse", "--symbolic-full-name", branch])
            if not stdout:
                return False

            full_branch_name = stdout[0].strip()

            if full_branch_name.startswith("refs/heads/"):
                return True
        except subprocess.CalledProcessError:
            pass

        return False

    def _git_rev_parse_verify(self, revision: str) -> list[str]:
        """Verify and return the parsed reference for a git revision."""
        # A missing full ref must not resolve to a tag named after that ref.
        ref = revision.removesuffix("^{commit}")
        if ref.startswith("refs/") and not any(char in ref for char in "^~:@"):
            try:
                self._run(["git", "show-ref", "--verify", "--quiet", ref])
            except subprocess.CalledProcessError as err:
                if err.returncode != 1:
                    raise
                raise GitRevisionDoesNotExistError(
                    f"The ref '{ref}' does not exist."
                ) from err
        stdout: list[str] = []
        error = False
        try:
            stdout, _ = self._run(
                ["git", "rev-parse", "--verify", "--end-of-options", revision]
            )
            if not stdout:
                error = True
        except subprocess.CalledProcessError:
            error = True

        if error:
            raise GitRevisionDoesNotExistError(
                f"The revision '{revision}' does not exist."
            )

        return stdout

    def _repo_fix_branch(self) -> bool:
        """Check out the correct revision branch if current branch differs."""
        # A fresh clone may already be at the requested commit.
        revision = cast("str", self["revision"])
        if not revision or self._matches_revision(revision):
            return False

        # Update the branch
        # A full refs/heads/ name would detach HEAD during checkout.
        branch = revision.removeprefix("refs/heads/")
        branch_ref = self._revision_branch_ref(revision)
        if branch_ref == f"refs/heads/{branch}":
            self._run(["git", "checkout", branch, "--"])
        elif branch_ref:
            self._run(["git", "checkout", "--track", "-b", branch, branch_ref])
        else:
            # Check if the commit ref exists
            try:
                commit = self._git_rev_parse_verify(f"{revision}^{{commit}}")[0]
            except GitRevisionDoesNotExistError as err:
                raise BatchFetchError(
                    f"The revision '{revision}' does not exist."
                ) from err
            self._run(["git", "checkout", "--detach", commit])

        self.add_output(self.indent_spaces + f"[INFO] Branch changed to {revision}\n")
        self.set_changed(changed=True)

        # Read branch again
        self._update_current_branch_name()
        return True

    def _git_fetch_origin(self) -> None:
        """Execute `git fetch origin` if it has not already been done."""
        # Fetch
        if not self._git_fetch_origin_done:
            cmd = ["git", "fetch", "origin"]
            self._run(cmd)
            self._git_fetch_origin_done = True

    def _repo_fix_remote_origin(self) -> None:
        """Ensure remote origin URL matches configuration and upstream sets."""
        correct_origin_url = cast("str", self[self.main_key])
        update_remote_origin = False

        try:
            origin_url = self._git_get_remote_url()
            if origin_url != correct_origin_url:
                update_remote_origin = True
        except GitRemoteError:
            update_remote_origin = True

        if update_remote_origin:
            # We must fetch the upstream branch BEFORE updating the remote,
            # because removing the remote drops the tracking configuration.
            upstream_branch = None
            if self.current_branch:
                with contextlib.suppress(BatchFetchError):
                    upstream_branch = self._get_upstream_branch()

            # Update remote
            try:
                self._git_set_remote_url(correct_origin_url)
                self.set_changed(changed=True)
            except GitRemoteError as err:
                raise BatchFetchError(str(err)) from err

            # Get the current branch
            if self.current_branch:
                try:
                    target_upstream = upstream_branch or f"origin/{self.current_branch}"

                    self.add_output(
                        self.indent_spaces + "[INFO] Git fetch origin reason: "
                        f"we need to set the upstream "
                        f"origin to {target_upstream}"
                        "\n"
                    )
                    self._git_fetch_origin()

                    cmd = ["git", "branch", f"--set-upstream-to={target_upstream}"]
                    _, _ = self._run(cmd)
                    # TODO: handle errors
                except subprocess.CalledProcessError as err:
                    raise BatchFetchError(str(err)) from err

    def _repo_fix_remotes(self) -> None:
        """Configure additional Git remotes defined in the task."""
        remotes = cast("dict[str, str]", self["remote"])
        if not remotes:
            return

        for remote_name, correct_url in remotes.items():
            update_remote = False
            try:
                current_url = self._git_get_remote_url(remote_name)
                if current_url != correct_url:
                    update_remote = True
            except GitRemoteError:
                update_remote = True

            if update_remote:
                try:
                    self._git_set_remote_url(url=correct_url, remote_name=remote_name)
                    self.set_changed(changed=True)
                    self.add_output(
                        self.indent_spaces + f"[INFO] Remote '{remote_name}' "
                        f"set to {correct_url}\n"
                    )
                except GitRemoteError as err:
                    self.set_error(error=True)
                    self.add_output(
                        self.indent_spaces + "[ERROR] Failed to set "
                        f"remote '{remote_name}': {err}\n"
                    )

    def _revision_branch_ref(self, revision: str) -> str | None:
        """Return the exact local or origin branch ref for REVISION, if present."""
        if revision.startswith("refs/") and not revision.startswith("refs/heads/"):
            return None
        branch = revision.removeprefix("refs/heads/")
        # Git gives a native full object ID precedence over a same-named ref.
        if not revision.startswith("refs/") and re.fullmatch(
            r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", revision
        ):
            head = self._run_get_firstline(["git", "rev-parse", "--verify", "HEAD"])
            if len(revision) == len(head):
                return None
        if branch == "HEAD":
            return None

        # Check if the branch exists remotely
        for branch_ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
            try:
                self._run(["git", "show-ref", "--verify", "--quiet", branch_ref])
            except subprocess.CalledProcessError as err:
                if err.returncode != 1:
                    raise
            else:
                return branch_ref
        return None

    def _matches_revision(self, revision: str) -> bool:
        """Return whether the current checkout satisfies REVISION."""
        # We also need tags because sometimes, a branch
        # returns a different commit revision
        if self._revision_branch_ref(revision):
            branch = revision.removeprefix("refs/heads/")
            try:
                head_ref = self._run_get_firstline(
                    ["git", "symbolic-ref", "-q", "HEAD"]
                )
            except subprocess.CalledProcessError as err:
                if err.returncode != 1:
                    raise
                return False
            return head_ref == f"refs/heads/{branch}"

        # Also check the commit revision in case
        # branch is a commit revision instead of a tag
        try:
            target = self._git_rev_parse_verify(f"{revision}^{{commit}}")[0]
        except GitRevisionDoesNotExistError:
            return False
        return self._git_ref() == target
