#!/usr/bin/env python3
"""Write and verify a single Onoats appcast and bind releases to its assets."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.parsers.expat import ExpatError

REPO = "vr000m/onoats-bot"
GITHUB = f"https://github.com/{REPO}"
API = f"repos/{REPO}/releases"
FEED = "https://onoats.dev/appcast.xml"
SPARKLE = "http://www.andymatuschak.org/xml-namespaces/sparkle"
SHA = r"[0-9a-f]{40}"
TAG = r"v[0-9]+\.[0-9]+\.[0-9]+"
# These are the tested commits that introduced the integrations. A release
# records the merges that brought them onto main.
RELEASE_MERGE_ANCHORS = {
    "updater": ("98bb5ba6648c9c2bae156d684408a28eaf16105d",),
    "onoats-start": (
        "2f83ca78839eb8c6898130dd3e2a13573004f8cf",
        "bc56b07c0c3da7161e7d1466918071244551c075",
    ),
}

ET.register_namespace("sparkle", SPARKLE)


class ReleaseError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def spark(name):
    return f"{{{SPARKLE}}}{name}"


def require_base64(value, size, label):
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, TypeError, binascii.Error):
        raise ReleaseError(f"invalid {label}") from None
    require(
        len(decoded) == size
        and base64.b64encode(decoded).decode("ascii") == value
        and any(decoded),
        f"invalid {label}",
    )


def release_names(tag):
    require(re.fullmatch(TAG, tag), "expected a tag of the form vX.Y.Z")
    dmg = f"Onoats-{tag[1:]}.dmg"
    return dmg, f"{dmg}.sha256", "appcast.xml"


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def require_file(path):
    require(
        path.is_file() and not path.is_symlink() and path.stat().st_size > 0,
        f"expected a nonempty regular file: {path}",
    )


def copy_assets(tag, source, destination):
    # Bind all three opens to one source directory and reject symlinks and
    # special files. O_NONBLOCK prevents a FIFO from hanging before fstat.
    source_fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in release_names(tag):
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_fd
            )
            with os.fdopen(fd, "rb") as original:
                metadata = os.fstat(original.fileno())
                require(
                    stat.S_ISREG(metadata.st_mode) and metadata.st_size > 0,
                    f"expected a nonempty regular file: {source / name}",
                )
                with (destination / name).open("xb") as snapshot:
                    shutil.copyfileobj(original, snapshot, length=1024 * 1024)
    finally:
        os.close(source_fd)


def check_checksum(dmg, checksum):
    require_file(dmg)
    require_file(checksum)
    sha256 = digest(dmg)
    require(
        checksum.stat().st_size <= 256
        and checksum.read_bytes() == f"{sha256}  {dmg.name}\n".encode("ascii"),
        "checksum does not cover the exact DMG bytes and filename",
    )
    return sha256


def read_plist(path):
    with path.open("rb") as stream:
        return plistlib.load(stream)


def app_metadata(info, tag):
    require(isinstance(info, dict), "invalid app version metadata")
    values = {
        field: info.get(field)
        for field in (
            "CFBundleShortVersionString",
            "CFBundleVersion",
            "LSMinimumSystemVersion",
        )
    }
    require(
        all(isinstance(value, str) for value in values.values()),
        "missing or invalid app version metadata",
    )
    version, build, macos = values.values()
    require(version == tag[1:], "app marketing version differs from the release tag")
    require(re.fullmatch(r"[0-9]+", build), "invalid app build number")
    require(
        re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", macos), "invalid minimum macOS version"
    )
    return version, build, macos


def appcast_tree(tag, info, dmg, signature):
    version, build, macos = app_metadata(info, tag)
    require_base64(signature, 64, "Sparkle EdDSA signature")
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    ET.SubElement(channel, "title").text = "Onoats Updates"
    ET.SubElement(channel, "link").text = FEED
    ET.SubElement(channel, "description").text = "Onoats app updates"
    item = ET.SubElement(channel, "item")
    release_page = f"{GITHUB}/releases/tag/{tag}"
    for name, value in (
        ("title", f"Onoats {version}"),
        ("link", release_page),
        (spark("version"), build),
        (spark("shortVersionString"), version),
        (spark("minimumSystemVersion"), macos),
        (spark("hardwareRequirements"), "arm64"),
    ):
        ET.SubElement(item, name).text = value
    ET.SubElement(
        item,
        "enclosure",
        {
            "url": f"{GITHUB}/releases/download/{tag}/{dmg.name}",
            "length": str(dmg.stat().st_size),
            "type": "application/x-apple-diskimage",
            spark("edSignature"): signature,
        },
    )
    return root


def parse_appcast(path):
    require_file(path)
    require(path.stat().st_size <= 16384, "appcast exceeds the size limit")
    raw = path.read_text(encoding="utf-8")
    require("<!" not in raw and "\x00" not in raw, "invalid appcast XML")
    root = ET.fromstring(raw)
    enclosure = root.find("./channel/item/enclosure")
    require(enclosure is not None, "appcast has no enclosure")
    signature = enclosure.get(spark("edSignature"))
    require_base64(signature, 64, "Sparkle EdDSA signature")
    return root, signature


def tree_shape(node):
    return (
        node.tag,
        node.attrib,
        (node.text or "").strip(),
        (node.tail or "").strip(),
        tuple(tree_shape(child) for child in node),
    )


def appcast_command(args):
    dmg_name, sum_name, _ = release_names(args.tag)
    require(
        args.dmg.name == dmg_name and args.checksum.name == sum_name,
        "DMG and checksum names must match the release tag",
    )
    check_checksum(args.dmg, args.checksum)
    info = read_plist(args.app / "Contents/Info.plist")
    if args.command == "write":
        require(args.signature is not None, "write requires --signature")
        tree = appcast_tree(args.tag, info, args.dmg, args.signature)
        ET.indent(tree)
        with args.appcast.open("xb") as stream:
            ET.ElementTree(tree).write(stream, encoding="utf-8", xml_declaration=True)
    else:
        require(args.signature is None, "verify reads the signature from the appcast")
    root, signature = parse_appcast(args.appcast)
    require(
        tree_shape(root)
        == tree_shape(appcast_tree(args.tag, info, args.dmg, signature)),
        "appcast fields do not match the verified app and DMG",
    )
    if args.command == "verify":
        print(signature)


def verify_bundle(app, tag, tagged_plist, sparkle_version):
    info = read_plist(app / "Contents/Info.plist")
    tagged = read_plist(tagged_plist)
    require(
        app_metadata(info, tag) == app_metadata(tagged, tag),
        "app build or minimum macOS version differs from the tagged Info.plist",
    )
    require(
        info.get("SUFeedURL") == tagged.get("SUFeedURL") == FEED,
        "app does not use the canonical production feed",
    )
    for field, expected in (
        ("SUAllowsAutomaticUpdates", False),
        ("SUAllowsPackageUpdates", False),
        ("SUShowReleaseNotes", False),
        ("SUEnableSystemProfiling", False),
        ("SUEnableAutomaticChecks", True),
        ("SUScheduledCheckInterval", 86400),
    ):
        for source, settings in (("app", info), ("tagged Info.plist", tagged)):
            actual = settings.get(field)
            require(
                type(actual) is type(expected) and actual == expected,
                f"invalid Sparkle policy {field} in {source}",
            )
    key = info.get("SUPublicEDKey")
    require_base64(key, 32, "app Sparkle public key")
    require(
        key == tagged.get("SUPublicEDKey"),
        "app Sparkle public key differs from the tag",
    )

    frameworks = app / "Contents/Frameworks"
    framework = frameworks / "Sparkle.framework"
    versions = framework / "Versions"
    current = versions / "B"
    members = {"Autoupdate", "Resources", "Sparkle", "Updater.app"}
    for directory, names in (
        (frameworks, {"Sparkle.framework"}),
        (framework, members | {"Versions"}),
        (versions, {"B", "Current"}),
        (current, members | {"_CodeSignature"}),
    ):
        require(
            directory.is_dir()
            and not directory.is_symlink()
            and {entry.name for entry in directory.iterdir()} == names,
            "app Sparkle framework layout differs from the verified layout",
        )
    require(
        (versions / "Current").readlink() == Path("B"), "invalid Sparkle Current link"
    )
    for name in members:
        require(
            (framework / name).readlink() == Path(f"Versions/Current/{name}")
            and not (current / name).is_symlink(),
            "invalid Sparkle framework link",
        )
    observed = read_plist(current / "Resources/Info.plist")
    require(
        isinstance(observed, dict)
        and observed.get("CFBundleShortVersionString") == sparkle_version,
        "app does not contain the pinned Sparkle version",
    )
    print(key)


def run_command(argv, stdout, cwd=None, env=None):
    env = dict(os.environ if env is None else env)
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return subprocess.run(
        argv,
        check=False,
        stdout=stdout,
        stderr=subprocess.PIPE,
        timeout=600,
        cwd=cwd,
        env=env,
    )


def run(*argv, stdout=subprocess.PIPE, first_error_line=False, cwd=None, env=None):
    result = run_command(argv, stdout, cwd, env)
    if result.returncode:
        message = f"{Path(argv[0]).name} failed running {argv[1]}"
        if first_error_line and result.stderr:
            first = result.stderr.splitlines()[0].decode(errors="replace")
            message += f": {first}"
        raise ReleaseError(message)
    return result.stdout


def all_anchors_reachable(command, anchors, commit):
    for anchor in anchors:
        ancestry = run_command(
            (*command, "merge-base", "--is-ancestor", anchor, commit), subprocess.PIPE
        )
        require(
            ancestry.returncode in (0, 1), "could not verify feature commit ancestry"
        )
        if ancestry.returncode == 1:
            return False
    return True


def verify_release_merges(git, root, target):
    path = "native/first-dmg-release-merges.txt"
    command = (git, "-C", root)
    try:
        lines = run(*command, "show", f"{target}:{path}").decode("ascii").splitlines()
    except (ReleaseError, UnicodeError):
        raise ReleaseError(
            f"cannot read first-release merge evidence at {target}"
        ) from None
    labels = tuple(RELEASE_MERGE_ANCHORS)
    require(len(lines) == len(labels), "first-release evidence must name both merges")
    commits = []
    for index, label in enumerate(labels):
        line = lines[index]
        match = re.fullmatch(rf"{label} ({SHA})", line)
        require(match, f"{label} merge evidence is pending or malformed")
        commits.append(match.group(1))
    require(
        commits[0] != commits[1], "first-release evidence must name distinct merges"
    )
    for index, label in enumerate(labels):
        commit = commits[index]
        try:
            parents = (
                run(*command, "rev-list", "--parents", "-n", "1", commit)
                .decode()
                .split()
            )
            require(
                len(parents) == 3 and parents[0] == commit,
                "expected a two-parent merge commit",
            )
            run(*command, "merge-base", "--is-ancestor", commit, target)
        except ReleaseError:
            raise ReleaseError(
                f"{label} must name a two-parent merge reachable from the target"
            ) from None

        before, incoming = parents[1:]
        anchors = RELEASE_MERGE_ANCHORS[label]
        require(
            all_anchors_reachable(command, anchors, incoming),
            f"{label} merge does not bring in the expected integration commits",
        )
        require(
            not all_anchors_reachable(command, anchors, before),
            f"{label} integration was already present before the recorded merge",
        )


def canonical_refs(git, *refs):
    # The remote is public. Start outside the checkout with no inherited Git
    # settings, and forbid discovery of a repository above the scratch folder.
    with tempfile.TemporaryDirectory(
        prefix="onoats-github-refs-", dir=os.path.realpath("/tmp")
    ) as scratch:
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": scratch,
            "XDG_CONFIG_HOME": scratch,
            "GIT_CEILING_DIRECTORIES": os.path.dirname(scratch),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_COUNT": "0",
            "GIT_TERMINAL_PROMPT": "0",
        }
        return run(
            git,
            "-C",
            scratch,
            "ls-remote",
            f"{GITHUB}.git",
            *refs,
            cwd=scratch,
            env=env,
        )


def verify_target(git, root, tag):
    release_names(tag)
    command = (git, "-C", root)
    ref = f"refs/tags/{tag}"
    target = (
        run(*command, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    )
    head = run(*command, "rev-parse", "HEAD").decode().strip()
    require(
        re.fullmatch(SHA, target) and head == target, "HEAD must be the tagged commit"
    )
    require(
        not run(*command, "status", "--porcelain", "--untracked-files=all"),
        "the working tree must be clean",
    )
    main_ref = "refs/heads/main"
    peeled = f"{ref}^{{}}"
    refs = {}
    output = canonical_refs(git, main_ref, ref, peeled)
    for line in output.decode().splitlines():
        sha, separator, name = line.partition("\t")
        require(
            separator
            and re.fullmatch(SHA, sha)
            and name in {main_ref, ref, peeled}
            and name not in refs,
            "invalid canonical repository refs",
        )
        refs[name] = sha
    require(
        ref in refs and refs.get(peeled, refs.get(ref)) == target,
        "tag does not resolve to the target commit on canonical GitHub",
    )
    require(main_ref in refs, "cannot resolve canonical main")
    try:
        run(*command, "merge-base", "--is-ancestor", target, refs[main_ref])
    except ReleaseError:
        raise ReleaseError(
            "target must be reachable from canonical main; refresh origin/main"
        ) from None
    verify_release_merges(git, root, target)
    return target


def parse_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate JSON field")
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=unique)


def gh_api(gh, endpoint, method, *args, stdout=subprocess.PIPE):
    return run(
        gh,
        "api",
        endpoint,
        "--hostname",
        "github.com",
        "--method",
        method,
        *args,
        stdout=stdout,
    )


def draft_snapshot(gh, tag, target):
    payload = parse_json(
        run(
            gh,
            "release",
            "view",
            tag,
            "--repo",
            f"github.com/{REPO}",
            "--json",
            "databaseId,isDraft,isPrerelease,tagName,targetCommitish,assets",
            first_error_line=True,
        )
    )
    require(
        isinstance(payload, dict)
        and payload.get("isDraft") is True
        and payload.get("isPrerelease") is False
        and payload.get("tagName") == tag
        and payload.get("targetCommitish") in ("main", target),
        "expected a stable draft for the exact tag and target",
    )
    number = payload.get("databaseId")
    assets = payload.get("assets")
    require(
        type(number) is int and number > 0 and isinstance(assets, list),
        "draft or asset metadata is invalid",
    )
    identities = {}
    ids = set()
    for asset in assets:
        require(isinstance(asset, dict), "invalid draft asset metadata")
        name, url, size = (asset.get(field) for field in ("name", "apiUrl", "size"))
        match = re.fullmatch(
            rf"https://api\.github\.com/{API}/assets/([1-9][0-9]*)",
            url if isinstance(url, str) else "",
        )
        require(
            isinstance(name, str)
            and name
            and name not in identities
            and match
            and type(size) is int
            and size >= 0,
            "invalid or duplicate draft asset identity",
        )
        asset_id = int(match.group(1))
        require(asset_id not in ids, "duplicate draft asset ID")
        ids.add(asset_id)
        identities[name] = (
            asset_id,
            size,
            asset.get("state"),
            asset.get("updatedAt"),
            asset.get("digest"),
        )
    return number, payload["targetCommitish"], identities


def original_hashes(tag, directory):
    names = release_names(tag)
    paths = {name: directory / name for name in names}
    for path in paths.values():
        require_file(path)
    dmg, checksum, appcast = names
    hashes = {dmg: check_checksum(paths[dmg], paths[checksum])}
    hashes.update({name: digest(paths[name]) for name in (checksum, appcast)})
    return paths, hashes


def remote_hash(gh, identity, path):
    asset_id, size, state, _, _ = identity
    require(
        path.stat().st_size == size and state == "uploaded",
        f"draft asset size or upload state differs for {path.name}",
    )
    with tempfile.TemporaryFile() as stream:
        gh_api(
            gh,
            f"{API}/assets/{asset_id}",
            "GET",
            "-H",
            "Accept: application/octet-stream",
            stdout=stream,
        )
        require(stream.tell() == size, f"downloaded asset size differs for {path.name}")
        stream.seek(0)
        h = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
        return h.hexdigest()


def upload_state(snapshot, hashes):
    contents = json.dumps((snapshot, hashes), sort_keys=True).encode("utf-8")
    return hashlib.sha256(contents).hexdigest()


def upload_snapshot(gh, tag, target, resume):
    snapshot = draft_snapshot(gh, tag, target)
    names = release_names(tag)
    present = snapshot[2]
    require(
        present.keys() <= set(names),
        "draft has assets outside the three canonical release assets",
    )
    if not resume:
        for name in names:
            require(
                name not in present,
                f"the draft already holds {name}: refusing to overwrite",
            )
    return snapshot


def upload_command(args):
    tag, gh = args.tag, args.gh
    names = release_names(tag)
    snapshot = upload_snapshot(gh, tag, args.target, args.resume)
    require(snapshot[0] == args.draft_id, "draft identity changed")
    present = snapshot[2]
    paths, hashes = original_hashes(tag, args.directory)
    if not args.dry_run:
        require(
            upload_state(snapshot, hashes) == args.expected,
            "draft or verified asset state changed between upload steps",
        )
    for name in names:
        if name in present:
            require(
                remote_hash(gh, present[name], paths[name]) == hashes[name],
                f"draft asset bytes differ for {name}",
            )
    require(
        draft_snapshot(gh, tag, args.target) == snapshot,
        "draft or asset identities changed during verification",
    )
    require(
        all(digest(paths[name]) == hashes[name] for name in names),
        "verified assets changed during verification",
    )
    if args.dry_run:
        print(upload_state(snapshot, hashes))
        return

    name = args.asset
    require(name in names, "upload needs a canonical release asset name")
    if name not in present:
        number = snapshot[0]
        require(
            draft_snapshot(gh, tag, args.target) == snapshot,
            "draft or asset identities changed before upload",
        )
        endpoint = f"https://uploads.github.com/{API}/{number}/assets?name={name}"
        result = parse_json(
            gh_api(
                gh,
                endpoint,
                "POST",
                "-H",
                "Content-Type: application/octet-stream",
                "--input",
                str(paths[name]),
            )
        )
        updated = draft_snapshot(gh, tag, args.target)
        require(
            isinstance(result, dict)
            and name in updated[2]
            and updated[2][name][0] == result.get("id")
            and updated[:2] == snapshot[:2]
            and {k: v for k, v in updated[2].items() if k != name} == present,
            "draft or asset identities changed during upload",
        )
        require(
            remote_hash(gh, updated[2][name], paths[name]) == hashes[name],
            f"uploaded asset bytes differ for {name}",
        )
        snapshot = updated
    print(upload_state(snapshot, hashes))


def publish_command(args):
    target = verify_target(args.git, args.root, args.tag)
    run(args.gh, "auth", "status", "--hostname", "github.com")
    snapshot = draft_snapshot(args.gh, args.tag, target)
    paths, hashes = original_hashes(args.tag, args.directory)
    dmg, _, appcast = paths.values()
    tagged = plistlib.loads(
        run(
            args.git,
            "-C",
            args.root,
            "show",
            f"{target}:native/onoats-menubar/Info.plist",
        )
    )
    root, signature = parse_appcast(appcast)
    require(
        tree_shape(root) == tree_shape(appcast_tree(args.tag, tagged, dmg, signature)),
        "appcast fields do not match the tagged app and retained DMG",
    )
    number, _, assets = snapshot
    require(
        set(paths) == set(assets), "draft must have exactly the three release assets"
    )
    record = {
        "schema": 1,
        "tag": args.tag,
        "target_commit": target,
        "draft_id": number,
        "assets": {
            name: {"id": assets[name][0], "sha256": value}
            for name, value in hashes.items()
        },
    }
    if args.publish:
        require_file(args.publish)
        receipt = parse_json(args.publish.read_bytes())
        require(
            json.dumps(receipt, sort_keys=True) == json.dumps(record, sort_keys=True),
            "smoke receipt does not describe these retained assets and this draft",
        )
    for name, path in paths.items():
        require(
            remote_hash(args.gh, assets[name], path) == hashes[name],
            f"draft asset bytes differ for {name}",
        )
    require(
        all(digest(paths[name]) == hashes[name] for name in paths),
        "retained assets changed during verification",
    )
    require(
        verify_target(args.git, args.root, args.tag) == target, "release target changed"
    )
    require(
        draft_snapshot(args.gh, args.tag, target) == snapshot,
        "draft or asset identities changed during verification",
    )
    if args.record:
        with args.record.open("x", encoding="utf-8") as stream:
            json.dump(record, stream, indent=2, sort_keys=True)
            stream.write("\n")
        print(f"Recorded verified draft smoke: {args.record}")
        return
    result = parse_json(
        gh_api(
            args.gh,
            f"{API}/{number}",
            "PATCH",
            "-F",
            "draft=false",
            "-f",
            "make_latest=true",
        )
    )
    require(
        isinstance(result, dict)
        and result.get("id") == number
        and result.get("tag_name") == args.tag
        and result.get("draft") is False,
        "GitHub did not confirm publication of the expected draft; inspect it before retrying",
    )
    print(
        f"Published {args.tag} as Latest. Run the live feed and production smoke checks."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for action in ("write", "verify"):
        command = commands.add_parser(action)
        command.add_argument("tag")
        for name in ("app", "dmg", "checksum", "appcast"):
            command.add_argument(name, type=Path)
        command.add_argument("--signature")
    copy = commands.add_parser("copy-assets")
    copy.add_argument("tag")
    copy.add_argument("source", type=Path)
    copy.add_argument("destination", type=Path)
    bundle = commands.add_parser("bundle")
    bundle.add_argument("app", type=Path)
    bundle.add_argument("tag")
    bundle.add_argument("plist", type=Path)
    bundle.add_argument("sparkle")
    target = commands.add_parser("target")
    for name in ("git", "root", "tag"):
        target.add_argument(name)
    merges = commands.add_parser("verify-merges")
    for name in ("git", "root", "target"):
        merges.add_argument(name)
    snapshot = commands.add_parser("snapshot")
    for name in ("gh", "tag", "target"):
        snapshot.add_argument(name)
    snapshot.add_argument("--resume", action="store_true")
    snapshot.add_argument("--report", action="store_true")
    upload = commands.add_parser("upload")
    for name in ("gh", "tag", "target"):
        upload.add_argument(name)
    upload.add_argument("draft_id", type=int)
    upload.add_argument("directory", type=Path)
    upload.add_argument("--resume", action="store_true")
    upload.add_argument("--dry-run", action="store_true")
    upload.add_argument("--asset")
    upload.add_argument("--expected")
    publish = commands.add_parser("publish")
    for name in ("gh", "git", "root", "tag"):
        publish.add_argument(name)
    publish.add_argument("directory", type=Path)
    mode = publish.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", type=Path)
    mode.add_argument("--publish", type=Path)
    args = parser.parse_args()
    try:
        if args.command in ("write", "verify"):
            appcast_command(args)
        elif args.command == "copy-assets":
            copy_assets(args.tag, args.source, args.destination)
        elif args.command == "bundle":
            verify_bundle(args.app, args.tag, args.plist, args.sparkle)
        elif args.command == "target":
            print(verify_target(args.git, args.root, args.tag))
        elif args.command == "verify-merges":
            verify_release_merges(args.git, args.root, args.target)
        elif args.command == "snapshot":
            if args.report:
                _, _, assets = draft_snapshot(args.gh, args.tag, args.target)
                for name in release_names(args.tag):
                    if name not in assets:
                        state = "not present"
                    elif assets[name][2] == "uploaded":
                        state = "present"
                    else:
                        state = "incomplete"
                    print(f"{name} is {state} on the draft")
            else:
                number, _, _ = upload_snapshot(
                    args.gh, args.tag, args.target, args.resume
                )
                print(number)
        elif args.command == "upload":
            upload_command(args)
        elif args.command == "publish":
            publish_command(args)
    except (
        ReleaseError,
        OSError,
        ValueError,
        plistlib.InvalidFileException,
        ET.ParseError,
        ExpatError,
        subprocess.TimeoutExpired,
    ) as error:
        print(f"onoats release: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
