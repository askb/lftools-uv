# -*- code: utf-8 -*-
# SPDX-License-Identifier: EPL-1.0
##############################################################################
# Copyright (c) 2017 The Linux Foundation and others.
#
# All rights reserved. This program and the accompanying materials
# are made available under the terms of the Eclipse Public License v1.0
# which accompanies this distribution, and is available at
# http://www.eclipse.org/legal/epl-v10.html
##############################################################################
"""Contains functions for various Nexus tasks."""

from __future__ import annotations

import configparser
import csv
import logging
import re
import sys
import xml.etree.ElementTree as et  # nosec
from time import sleep
from typing import Any, cast

import requests
import yaml
from defusedxml import DefusedXmlException
from defusedxml import ElementTree as defused_et

from lftools_uv import config
from lftools_uv.nexus import Nexus, util
from lftools_uv.output import echo

log = logging.getLogger(__name__)

_RELEASE_REQUEST_TIMEOUT = 60  # seconds

# Template markers a user may leave in a copied example: ${VAR}, $VAR (upper
# case, as environment variables are named) and <text>.
# Nothing here expands them, so sending one to Nexus would set it as a password.
# A ${...} anywhere in a value, as in deploy-${VAR}, is a template; $VAR and
# <text> count only as the whole value, since a generated password may hold
# a dollar or angle bracket followed by other characters.
_EMBEDDED_PLACEHOLDER = re.compile(r"\$\{[^}]*\}")
_WHOLE_PLACEHOLDER = re.compile(r"\$[A-Z_][A-Z0-9_]*|<[^>]*>")


def _credential_problem(value: object) -> str | None:
    """Describe why a credential value is unusable, without quoting it."""
    if value is None:
        return "is empty"
    # YAML reads unquoted false, 123, [] or {} as non-strings; Nexus would
    # receive them as given, so refuse anything that is not text.
    if not isinstance(value, str):
        return "is not a string; quote it in the YAML file"
    if not value.strip():
        return "is empty"
    if _EMBEDDED_PLACEHOLDER.search(value) or _WHOLE_PLACEHOLDER.fullmatch(value.strip()):
        return "is an unresolved placeholder"
    return None


def _require_admin_settings(settings: object, settings_file: str) -> dict[str, Any]:
    """Exit unless the settings file holds a Nexus URL and usable admin credentials."""
    if not isinstance(settings, dict):
        log.error(f"{settings_file} must contain a mapping of settings")
        sys.exit(1)
    for setting in ["nexus", "user", "password"]:
        if setting not in settings:
            log.error(f"{setting} needs to be defined in {settings_file}")
            sys.exit(1)
    for setting in ["user", "password"]:
        problem = _credential_problem(settings[setting])
        if problem:
            log.error(f"{setting} in {settings_file} {problem}; set it in a private copy of the file")
            sys.exit(1)
    return cast(dict[str, Any], settings)


def _repo_password_problems(repositories: object, parent: str = "") -> list[str]:
    """List every repository in the tree whose password cannot be used."""
    if not isinstance(repositories, dict):
        return [f"repositories under {parent or 'the top level'} must be a mapping"]
    problems: list[str] = []
    for name, repo in repositories.items():
        path = f"{parent}/{name}" if parent else str(name)
        if not isinstance(repo, dict):
            problems.append(f"repository {path} must be a mapping")
            continue
        problem = _credential_problem(repo.get("password"))
        if problem:
            problems.append(f"password for repository {path} {problem}")
        if "repositories" in repo:
            problems.extend(_repo_password_problems(repo["repositories"], path))
    return problems


def _require_repo_passwords(repositories: object, config_file: str) -> None:
    """Exit, naming each offending repository, unless every password is usable.

    The whole tree is checked before anything is provisioned, so a bad password
    on a later repository cannot leave the ones before it half created.
    """
    problems = _repo_password_problems(repositories)
    for problem in problems:
        log.error(f"{problem} in {config_file}")
    if problems:
        sys.exit(1)


def _ini_admin_credentials(url: str) -> tuple[str, str]:
    """Return the lftools.ini username and password for a Nexus URL, or exit."""
    section = url.replace("https://", "")
    credentials = (config.get_setting(section, "username"), config.get_setting(section, "password"))
    for setting, value in zip(("username", "password"), credentials, strict=True):
        problem = _credential_problem(value)
        if problem:
            log.error(f"{setting} for {section} in lftools.ini {problem}")
            sys.exit(1)
    return credentials


def get_credentials(settings_file: str | None, url: str | None = None) -> dict[str, str]:
    """Return credentials for Nexus instantiation."""

    if settings_file:
        try:
            with open(settings_file) as f:
                settings: dict[str, str] = yaml.safe_load(f)
        except OSError as exc:
            log.error(f'Error reading settings file "{settings_file}": {exc}')
            sys.exit(1)

        if url and {"user", "password"}.issubset(settings):
            settings["nexus"] = url
            return settings
        elif {"nexus", "user", "password"}.issubset(settings):
            return settings
    elif url:
        try:
            auth_url = url.replace("https://", "")
            user = config.get_setting(auth_url, "username")
            password = config.get_setting(auth_url, "password")
        except (configparser.NoOptionError, configparser.NoSectionError):
            log.info("Failed to get nexus credentials; using empty username and password.")
            return {"nexus": url, "user": "", "password": ""}
        return {"nexus": url, "user": user, "password": password}
    log.error("Please define a settings.yaml file, or include a url if using " + "lftools.ini")
    sys.exit(1)


def get_url(settings_file: str | None) -> str:
    """Return URL from settings file, if it exists."""
    if settings_file:
        try:
            with open(settings_file) as f:
                settings = yaml.safe_load(f)
        except OSError as exc:
            log.error(f'Error reading settings file "{settings_file}": {exc}')
            sys.exit(1)

        if "nexus" in settings:
            return str(settings["nexus"])

    return ""


def reorder_staged_repos(settings_file: str) -> None:
    """Reorder staging repositories in Nexus.

    NOTE: This is a hack for forcing the 'Staging Repositories' repo group
    to be in the correct reverse sorted order. There is a problem with
    Nexus where it is not doing this like it should be.
    """
    with open(settings_file) as f:
        settings = _require_admin_settings(yaml.safe_load(f), settings_file)

    _nexus = Nexus(settings["nexus"], settings["user"], settings["password"])

    try:
        repo_id = _nexus.get_repo_group("Staging Repositories")
    except LookupError as exc:
        log.error(f"Staging repository 'Staging Repositories' cannot be found: {exc}")
        sys.exit(1)

    repo_details = cast(dict[str, Any], _nexus.get_repo_group_details(repo_id))

    sorted_repos = sorted(repo_details["repositories"], key=lambda k: k["id"], reverse=True)

    for repos in sorted_repos:
        del repos["resourceURI"]
        del repos["name"]

    repo_update = repo_details
    repo_update["repositories"] = sorted_repos
    del repo_update["contentResourceURI"]
    del repo_update["repoType"]

    _nexus.update_repo_group_details(repo_id, repo_update)


def create_repos(config_file: str, settings_file: str | None, url: str) -> None:
    """Create repositories as defined by configuration file.

    :arg str config_file: Configuration file containing repository definitions that
        will be used to create the new Nexus repositories.
    :arg str settings: Settings file containing administrative credentials and
        information.
    :arg str url: url in the format https:// user nad password will be taken from lftools-uv
    if url is provided.
    """
    with open(config_file) as f:
        repo_config = yaml.safe_load(f)

    for setting in ["email_domain", "base_groupId", "repositories"]:
        if setting not in repo_config:
            log.error(f"{setting} needs to be defined in {config_file}")
            sys.exit(1)

    if settings_file:
        with open(settings_file) as f:
            settings = _require_admin_settings(yaml.safe_load(f), settings_file)
        nexus_url, username, password = settings["nexus"], settings["user"], settings["password"]
    else:
        nexus_url = url
        username, password = _ini_admin_credentials(url)

    _require_repo_passwords(repo_config["repositories"], config_file)

    _nexus = Nexus(nexus_url, username, password)

    def create_nexus_perms(
        name: str, targets: list[str], email: str, password: str, extra_privs: list[str] | None = None
    ) -> None:
        if extra_privs is None:
            extra_privs = []
        try:
            target_id = _nexus.get_target(name)
        except LookupError:
            target_id = _nexus.create_target(name, targets)

        privs_set = [
            "create",
            "delete",
            "read",
            "update",
        ]

        privs: dict[str, str] = {}
        for priv in privs_set:
            try:
                privs[priv] = _nexus.get_priv(name, priv)
                log.info(f"Creating {priv} privileges.")
            except LookupError:
                privs[priv] = _nexus.create_priv(name, target_id, priv)

        try:
            role_id = _nexus.get_role(name)
            log.info(f"Role {role_id} already exists.")
        except LookupError:
            role_id = _nexus.create_role(name, list(privs.values()))

        try:
            _nexus.get_user(name)
            log.info(f"User {name} already exists.")
        except LookupError:
            _nexus.create_user(name, email, role_id, password, extra_privs)

    def build_repo(
        repo: str,
        repoId: str,
        config: dict[str, Any],
        base_groupId: str,
        global_privs: list[str],
        email_domain: str,
        strict: bool = True,
    ) -> None:
        log.info(f"-> Building for {base_groupId}.{repo} in Nexus")
        groupId = f"{base_groupId}.{repo}"
        target = util.create_repo_target_regex(groupId, strict)

        extra_privs: list[str] = []
        if global_privs:
            extra_privs = list(global_privs)
            if "extra_privs" in config:
                extra_privs += config["extra_privs"]
            log.info("Privileges for this repo:" + ", ".join(extra_privs))
        elif "extra_privs" in config:
            extra_privs = config["extra_privs"]
            log.info("Privileges for this repo:" + ", ".join(extra_privs))

        create_nexus_perms(repoId, [target], email_domain, config["password"], extra_privs)

        log.info(f"-> Finished successfully for {base_groupId}.{repo}!!\n")

        if "repositories" in config:
            for sub_repo in config["repositories"]:
                sub_repo_id = f"{repoId}-{sub_repo}"
                build_repo(sub_repo, sub_repo_id, config["repositories"][sub_repo], groupId, extra_privs, email_domain)

    log.warning("Nexus repo creation started. Aborting now could leave tasks undone!")
    if "global_privs" in repo_config:
        global_privs = repo_config["global_privs"]
    else:
        global_privs = []
    if "strict_url_regex" in repo_config:
        strict = repo_config["strict_url_regex"]
    else:
        strict = True

    for repo in repo_config["repositories"]:
        build_repo(
            repo,
            repo,
            repo_config["repositories"][repo],
            repo_config["base_groupId"],
            global_privs,
            repo_config["email_domain"],
            strict,
        )


def create_roles(config_file: str, settings_file: str) -> None:
    """Create Nexus roles as defined by configuration file.

    :arg str config: Configuration file containing role definitions that
        will be used to create the new Nexus roles.
    :arg str settings: Settings file containing administrative credentials and
        information.
    """
    with open(config_file) as f:
        role_config = yaml.safe_load(f)

    with open(settings_file) as f:
        settings = _require_admin_settings(yaml.safe_load(f), settings_file)

    _nexus = Nexus(settings["nexus"], settings["user"], settings["password"])

    required_settings = ["name", "roles"]
    for role in role_config:
        for setting in required_settings:
            if setting not in role_config[role]:
                log.error(
                    f"{setting} not defined for role {role}. Please ensure that {required_settings} are defined for each role in {config_file}"
                )
                sys.exit(1)

        subrole_ids = []
        for subrole in role_config[role]["roles"]:
            subrole_id = _nexus.get_role(subrole)
            subrole_ids.append(subrole_id)
        role_config[role]["roles"] = subrole_ids

        if "description" not in role_config[role]:
            role_config[role]["description"] = role_config[role]["name"]

        if "privileges" in role_config[role]:
            priv_ids = []
            for priv in role_config[role]["privileges"]:
                priv_ids.append(_nexus.get_priv_by_name(priv))
            role_config[role]["privileges"] = priv_ids
        else:
            role_config[role]["privileges"] = []

    for role in role_config:
        _nexus.create_role(
            role_config[role]["name"],
            role_config[role]["privileges"],
            role,
            role_config[role]["description"],
            role_config[role]["roles"],
        )


def search(settings_file: str | None, url: str | None, repo: str, pattern: str | None) -> list[dict[str, Any]]:
    """Return of list of images in the repo matching the pattern.

    :arg str settings_file: Path to yaml file with Nexus settings.
    :arg str url: Nexus URL. Overrides settings.yaml.
    :arg str repo: The Nexus repository to audit.
    :arg str pattern: The pattern to search for in repo.
    """
    if not url and settings_file:
        url = get_url(settings_file)
    if not url:
        log.error(
            "ERROR: No Nexus URL provided. Please provide Nexus URL in "
            + "settings file or with the --server parameter."
        )
        sys.exit(1)

    _nexus = Nexus(url)

    # Check for NoneType, remove CLI escape characters from pattern
    if not pattern:
        pattern = ""
    pattern = pattern.replace("\\", "")

    all_images = _nexus.search_images(repo, pattern)

    # Ensure all of our images has a value for each of the keys we will use
    included_keys = ["name", "version", "id"]
    images = []
    for image in all_images:
        image_dict = cast(dict[str, Any], image)
        if set(included_keys).issubset(image_dict):
            # Keep only the keys we're using
            restricted_image = {}
            for key in included_keys:
                restricted_image[key] = image_dict[key]
            images.append(restricted_image)
    return images


def output_images(images: list[dict[str, Any]], csv_path: str | None = None) -> None:
    """Output a list of images to stdout, or a provided file path.

    This method expects a list of dicts with, at a minimum, "name", "version",
    and "id" fields defined in each.
    :arg list images: Images to output.
    :arg str csv_path: Path to write out csv file of matching images.
    """
    if not images:
        log.warning(f"{__name__}.{sys._getframe().f_code.co_name} called with empty images list")
        return
    count = len(images)
    included_keys = images[0].keys()

    if csv_path:
        with open(csv_path, "w", newline="") as out_file:
            dw = csv.DictWriter(out_file, fieldnames=included_keys, quoting=csv.QUOTE_ALL)
            dw.writeheader()
            for image in images:
                dw.writerow({k: v for k, v in image.items() if k in included_keys})

    for image in images:
        echo("Name: {}\nVersion: {}\nID: {}\n\n".format(image["name"], image["version"], image["id"]))
    log.info(f"Found {count} images matching the query")


def delete_images(settings_file: str | None, url: str | None, images: list[dict[str, Any]]) -> None:
    """Delete all images in a list.

    :arg str settings_file: Path to yaml file with Nexus settings.
    :arg list images: List of images to delete.
    """
    credentials = get_credentials(settings_file, url)

    _nexus = Nexus(credentials["nexus"], credentials["user"], credentials["password"])

    for image in images:
        _nexus.delete_image(image)


def get_activity_text(act_element: et.Element) -> str:
    """Extract ordered `<value>` text strings from a stagingActivityEvent Element.

    Returns a single string joined by ' --> ' or empty string if none found.
    """
    values = []
    # Each property lives under ./properties/stagingProperty/value
    for prop in act_element.findall("./properties/stagingProperty"):
        val = prop.find("value")
        if val is not None and val.text is not None:
            # Normalize internal whitespace like BeautifulSoup would
            cleaned = " ".join(val.text.split())
            values.append(cleaned)
    return " --> ".join(values)


def add_str_if_not_exist(new_str: et.Element, existing_str_lst: list[str]) -> bool:
    """Will return True if the new string provided is not already in the list of strings."""
    addthis = True
    for fail2txt in existing_str_lst:
        if new_str.text is not None and new_str.text in fail2txt:
            addthis = False
    return addthis


def find_release_time(events: list[et.Element]) -> str | None:
    """Returns the time when a repository was released, or None if it has not been released yet."""
    for event in events:
        name = event.find("name")
        stopped = event.find("stopped")
        if name is not None and name.text == "release" and stopped is not None:
            return stopped.text
    return None


def _is_transitioning(_nexus: Nexus, repo: str) -> bool:
    """Return True while Nexus is still working on a staging repository."""
    url = f"{_nexus.baseurl}/staging/repository/{repo}"
    response = requests.get(url, auth=_nexus.auth, timeout=_RELEASE_REQUEST_TIMEOUT)
    if response.status_code != 200:
        raise requests.HTTPError(
            f"Reading the state of {repo} failed with the following error:\n{response.status_code}: {response.text}"
        )
    try:
        root = defused_et.fromstring(response.text)
    except (et.ParseError, DefusedXmlException) as e:
        raise requests.HTTPError(f"Failed to parse repository XML: {e}") from e
    transitioning: str | None = root.findtext("transitioning")
    return transitioning == "true"


def release_staging_repos(repos: tuple[str, ...], verify: bool, nexus_url: str = "", max_wait: int = 60) -> None:
    """Release one or more staging repos.

    :arg tuple repos: A tuple containing one or more repo name strings.
    :arg str nexus_url: Optional URL of target Nexus server.
    :arg flag --verify-only: Only verify repo and exit.
    :arg int max_wait: Minutes to wait for Nexus to release each repo
        before raising ``TimeoutError``.
    """
    credentials = get_credentials(None, nexus_url)
    _nexus = Nexus(credentials["nexus"], credentials["user"], credentials["password"])
    to_release = []
    # Repositories whose release had started when they were verified.
    releasing: set[str] = set()

    for repo in repos:
        # Verify repo before releasing
        activity_url = f"{_nexus.baseurl}/staging/repository/{repo}/activity"
        # Avoid logging full URL to prevent clear-text credential taint (CodeQL)
        log.debug("Verifying staging repository activity for: %s", repo)
        response = requests.get(activity_url, auth=_nexus.auth, timeout=_RELEASE_REQUEST_TIMEOUT)

        if response.status_code != 200:
            raise requests.HTTPError(
                f"Verification of repo failed with the following error:\n{response.status_code}: {response.text}"
            )

        # Parse activity XML using ElementTree (removes BeautifulSoup dependency)
        try:
            root = et.fromstring(response.text)  # nosec
        except et.ParseError as e:
            raise requests.HTTPError(f"Failed to parse activity XML: {e}") from e

        values = root.findall(".//value")
        activities = root.findall(".//stagingActivityEvent")
        failures = []
        failures2 = []
        successes = []
        is_repo_closed = []

        for act in activities:
            act_text = "".join(act.itertext())
            if re.search("ruleFailed", act_text):
                failures2.append(get_activity_text(act))
            if re.search("repositoryCloseFailed", act_text):
                failures2.append(get_activity_text(act))
            if re.search("repositoryReleased", act_text):
                successes.append(get_activity_text(act))
            if re.search("repositoryClosed", act_text):
                is_repo_closed.append(get_activity_text(act))

        # Check for other failures (old code part). only add them if not already there
        # Should be possible to remove this part, but could not find a sample XML with these values.
        for message in values:
            msg_text = message.text or ""
            if re.search("StagingRulesFailedException", msg_text):
                if add_str_if_not_exist(message, failures2):
                    failures.append(msg_text)
            if re.search("Invalid", msg_text):
                if add_str_if_not_exist(message, failures2):
                    failures.append(msg_text)

        if len(failures) != 0 or len(failures2) != 0:
            log.info("\n".join(map(str, failures2)))
            log.info("\n".join(map(str, failures)))
            log.info("One or more rules failed")
            sys.exit(1)
        else:
            log.info("PASS: No rules have failed")

        # repositoryReleased can show before the release activity stops;
        # skip only a finished release and wait on one still running.
        if len(successes) != 0 and find_release_time(root.findall("./stagingActivity")) is not None:
            log.info("\n".join(map(str, successes)))
            log.info("Nothing to do: Repository already released")
            continue

        if len(is_repo_closed) == 0:
            log.info(is_repo_closed)
            log.info("Repository is not in closed state")
            sys.exit(1)
        else:
            log.info(f"PASS: Repository {is_repo_closed[0]} is in closed state")

        log.info(f"Successfully verified {str(repo)}")
        to_release.append(repo)
        if len(successes) != 0:
            releasing.add(repo)

    if not verify:
        log.info("running release")
        for repo in to_release:
            data = {"data": {"stagedRepositoryIds": [repo]}}
            log.debug("Sending staging repository release request")
            request_url = f"{_nexus.baseurl}/staging/bulk/promote"
            # Avoid logging full URL to prevent clear-text credential taint (CodeQL)
            log.debug("Releasing staging repository: %s", repo)
            # A retried release can find an earlier run's promotion still in
            # progress, and Nexus refuses a second promote of it with HTTP 500.
            if repo in releasing or _is_transitioning(_nexus, repo):
                log.info(f"An earlier run is already releasing {repo}")
            else:
                log.info(f"Requesting Nexus to release {repo}")
                response = requests.post(request_url, json=data, auth=_nexus.auth, timeout=_RELEASE_REQUEST_TIMEOUT)
                if response.status_code == 500 and "already transitioning" in response.text:
                    log.info(f"Another run is already releasing {repo}")
                elif response.status_code != 201:
                    raise requests.HTTPError(
                        f"Release failed with the following error:\n{response.status_code}: {response.text}"
                    )
                else:
                    log.info(f"Nexus is now working on releasing {str(repo)}")

            # Hang out until the repo is fully released
            log.info(f"Waiting for Nexus to complete releasing {str(repo)}")
            wait_seconds = 20
            wait_iteration = 0
            consecutive_failures = 0
            activity_url = f"{_nexus.baseurl}/staging/repository/{repo}/activity"
            sleep(5)  # Quick sleep to allow small repos to release.
            while True:
                if wait_seconds * wait_iteration >= max_wait * 60:
                    raise TimeoutError(
                        f"Nexus did not finish releasing {repo} within {max_wait} minute(s); "
                        "check the repository in Nexus before retrying"
                    )
                try:
                    response_text = requests.get(activity_url, auth=_nexus.auth, timeout=_RELEASE_REQUEST_TIMEOUT).text
                    consecutive_failures = 0
                    root = et.fromstring(response_text)  # nosec
                    time = find_release_time(root.findall("./stagingActivity"))
                    if time is not None:
                        log.info(f"Repo released at: {time}")
                        break

                except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                    # Ignore failures unless they pile up. We do this because we seem to be facing transient
                    # issues (like DNS failures) and completing repository release here is absolutely critical,
                    # as otherwise this can lead to failing to perform post-release steps, which cannot be
                    # manually recovered.
                    consecutive_failures += 1
                    if consecutive_failures > 50:
                        raise e
                    log.warn(e, stack_info=True, exc_info=True)

                sleep(wait_seconds)
                wait_iteration += 1
                log.info(f"Still waiting... {wait_seconds * wait_iteration:>4d} seconds gone")
