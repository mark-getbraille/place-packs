"""Keep the damaged packs of one "Build place packs" run from being published (.github/workflows/guard-run.yml).

Why: until December 2026, a source that could not be downloaded made its region's pack mark every place of that
source as "ended last month" (fixed in placepacks/writer.py, merge_history carry). A run that was already building
when the fix came still runs the old code. Its publish job takes every pack-<region> artifact of the run. This tool
watches such a run and, for each region whose build was damaged, deletes that region's pack artifact before the
publish takes it. The publish then keeps the region's previous pack (packs.json keeps the old entry; a parent put
together from its sub-regions takes the missing child's pack from the release). Once the run has published, the
damaged regions are built again with the fixed code (a new run of build-packs.yml with just those regions).

A region's build is damaged when its log shows that:
  - OpenStreetMap (source "osm") was not downloaded ("osm: failed (...)" or "osm: skipped (...)"), or
  - its national files did not arrive (MIN_PREPARE_MISSES or more sources "... not downloaded by the prepare job" /
    "... not prepared (see the prepare job)": the 36 GB national-split artifact did not download).

If the publish job has already downloaded the artifacts when a damaged region is found (the last build finished
just before the publish began), the run is cancelled while the publish is still uploading (packs.json, the list the
programs read, is uploaded last), the damaged artifacts are deleted, and the run's packs are published again by a
"publish_only" run of build-packs.yml (also_from_run).

    python tools/guard_run.py watch --run 46885264911 --repo owner/name [--max-minutes 340] [--rebuild]

Only the GitHub REST API, through the gh command (GH_TOKEN: the workflow's own token, with actions: write). Standard
library only.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time

MIN_PREPARE_MISSES = 3          # sources missing their national file: the region's national files did not arrive
POLL_SECONDS = 30               # between two looks at the run (the publish downloads its artifacts ~2 min after start)
STATUS = re.compile(r"^\S+Z (?P<sid>[a-z0-9][a-z0-9-]*): (?P<st>ok|failed|skipped|not refreshed) \((?P<why>.*)\)"
                    r"(?: \[\d+ s\])?\s*$", re.MULTILINE)
PREPARE = ("not downloaded by the prepare job", "not prepared (see the prepare job)")


def region_of(job_name):
    """The region id of a build leg's job name ("build (us-colorado, north-america/us/colorado, us-colorado)"), or
    "" for any other job."""
    m = re.match(r"^build \(([a-z0-9-]+),", job_name or "")
    return m.group(1) if m else ""


def judge(log_text):
    """Why a region's build is damaged (a list of plain sentences; [] when it is fine), from its job log."""
    osm, prepare = None, set()
    for m in STATUS.finditer(log_text or ""):
        if m["sid"] == "osm" and m["st"] in ("failed", "skipped"):
            osm = m["why"]
        if m["st"] in ("failed", "skipped") and any(p in m["why"] for p in PREPARE):
            prepare.add(m["sid"])
    why = []
    if osm is not None:
        why.append(f"OpenStreetMap was not downloaded ({osm[:120]})")
    if len(prepare) >= MIN_PREPARE_MISSES:
        why.append(f"its national files did not arrive ({len(prepare)} sources, such as "
                   f"{', '.join(sorted(prepare)[:4])})")
    return why


def gh(*args, method="GET", text=False):
    """One GitHub REST call through gh (its JSON, or its text with text=True)."""
    cmd = ["gh", "api", "-X", method, *args]
    for attempt in range(4):
        done = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if done.returncode == 0:
            return done.stdout if text else (json.loads(done.stdout) if done.stdout.strip() else {})
        print(f"  gh api {args[0][:120]}: {done.stderr.strip()[:300]}", flush=True)
        if "404" in done.stderr or "403" in done.stderr or attempt == 3:
            raise RuntimeError(f"gh api {' '.join(args)}: {done.stderr.strip()[:300]}")
        time.sleep(20 * (attempt + 1))
    return None


def job_log(repo, job_id, opener=None):
    """A job's log as text, straight from the REST API (gh refuses to print logs: they hold terminal colour codes).
    The token goes only to api.github.com, not on to the log storage the answer redirects to."""
    import urllib.request
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/actions/jobs/{int(job_id)}/logs",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "place-packs-guard/1"})
    req.add_unredirected_header("Authorization", f"Bearer {os.environ.get('GH_TOKEN', '')}")
    with (opener or urllib.request.urlopen)(req, timeout=300) as r:
        return r.read().decode("utf-8", "replace")


def pages(path, key):
    """Every item of a paged list (jobs, artifacts)."""
    out, page = [], 1
    while True:
        got = gh(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        items = got.get(key, [])
        out += items
        if len(items) < 100:
            return out
        page += 1


class Guard:
    """The watch of one run (see the module docstring)."""

    def __init__(self, repo, run, say=lambda text: print(text, flush=True)):
        """repo: "owner/name"; run: the run id (digits)."""
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"\d+", str(run)):
            raise SystemExit("guard_run: a repository owner/name and a run id (digits) are needed")
        self.repo, self.run, self.say = repo, str(run), say
        self.judged = {}                # region -> [why] ([] fine)
        self.deleted = []               # regions whose artifact this watch deleted

    def jobs(self):
        """The run's jobs."""
        return pages(f"repos/{self.repo}/actions/runs/{self.run}/jobs?filter=latest", "jobs")

    def artifacts(self):
        """{name: id} of the run's artifacts that have not expired."""
        return {a["name"]: a["id"] for a in pages(f"repos/{self.repo}/actions/runs/{self.run}/artifacts", "artifacts")
                if not a.get("expired")}

    def look(self, jobs):
        """Judge every build leg that finished since the last look; delete the damaged regions' artifacts. Returns
        the regions whose artifact was deleted now."""
        now, artifacts = [], None
        for job in jobs:
            region = region_of(job.get("name"))
            if not region or region in self.judged or job.get("status") != "completed":
                continue
            if job.get("conclusion") != "success":
                self.judged[region] = []        # no artifact: the publish keeps the region's previous pack
                continue
            try:
                log = job_log(self.repo, job["id"])
            except (OSError, RuntimeError) as e:
                self.say(f"{region}: its log is not readable yet ({e}); asked again next time")
                continue
            self.judged[region] = judge(log)
            if not self.judged[region]:
                continue
            artifacts = artifacts if artifacts is not None else self.artifacts()
            name = f"pack-{region}"
            if name in artifacts:
                gh(f"repos/{self.repo}/actions/artifacts/{artifacts[name]}", method="DELETE")
                self.deleted.append(region)
                now.append(region)
                self.say(f"{region}: damaged ({'; '.join(self.judged[region])}): its packs are not published "
                         f"this time; it keeps its previous packs")
            else:
                self.say(f"{region}: damaged ({'; '.join(self.judged[region])}); its artifact is already gone")
        return now

    def damaged(self):
        """The damaged regions found so far, sorted."""
        return sorted(r for r, why in self.judged.items() if why)


def publish_state(jobs):
    """(publish job or None, True when its artifacts may already be downloaded)."""
    pub = next((j for j in jobs if j.get("name") == "publish"), None)
    if pub is None or pub.get("status") in ("queued", "waiting", "pending", "requested"):
        return pub, False
    if pub.get("status") == "completed":
        return pub, True
    steps = pub.get("steps") or []
    started = [s for s in steps if "download-artifact" in (s.get("name") or "") and s.get("status") != "queued"]
    return pub, bool(started) or not steps


def dispatch(repo, inputs, say=print):
    """Start build-packs.yml on main with these inputs (all sent as text, as workflow_dispatch takes them)."""
    args = [f"repos/{repo}/actions/workflows/build-packs.yml/dispatches", "-f", "ref=main"]
    for k, v in inputs.items():
        args += ["-f", f"inputs[{k}]={str(v).lower() if isinstance(v, bool) else v}"]
    gh(*args, method="POST")
    say(f"build-packs.yml started with {json.dumps(inputs)}")


def wait_for_no_pending(repo, say=print, minutes=180):
    """Wait until no run of build-packs.yml is waiting to start: GitHub keeps one waiting run per concurrency group
    and cancels an older one when another is started."""
    end = time.time() + 60 * minutes
    while time.time() < end:
        runs = gh(f"repos/{repo}/actions/workflows/build-packs.yml/runs?per_page=10").get("workflow_runs", [])
        if not any(r.get("status") in ("queued", "pending", "waiting", "requested") for r in runs):
            return True
        time.sleep(60)
    say("A run of build-packs.yml was still waiting to start; nothing more is started.")
    return False


def watch(repo, run, max_minutes, rebuild, say=lambda text: print(text, flush=True), summary=None):
    """The watch (see the module docstring). Returns "done" when the run has ended (and the rebuild has been
    started), else "more" (this job's time is up; the next job of guard-run.yml goes on)."""
    g = Guard(repo, run, say)
    end = time.time() + 60 * max_minutes
    result, republished = "more", False
    while time.time() < end:
        info = gh(f"repos/{repo}/actions/runs/{run}")
        jobs = g.jobs()
        # The publish's state BEFORE this look: an artifact deleted after the publish began taking them is late.
        pub, taken = publish_state(jobs)
        now = g.look(jobs)
        say(f"{time.strftime('%H:%M:%S')} {len(g.judged)} legs judged, damaged so far: {', '.join(g.damaged()) or 'none'}")
        if now and taken:
            if pub.get("status") == "completed":
                say(f"Too late for {', '.join(now)}: the run had already published them; the rebuild below makes "
                    f"them again with the fixed code.")
            else:
                say(f"The publish had already taken the packs of {', '.join(now)}: the run is cancelled before it "
                    f"uploads its list (packs.json, last), and its packs are published again without them.")
                gh(f"repos/{repo}/actions/runs/{run}/cancel", method="POST")
                for _ in range(90):
                    info = gh(f"repos/{repo}/actions/runs/{run}")
                    if info.get("status") == "completed":
                        break
                    time.sleep(20)
                if wait_for_no_pending(repo, say):
                    dispatch(repo, {"publish_only": True, "also_from_run": str(run)}, say)
                republished = True
        if info.get("status") == "completed":
            g.look(g.jobs())                    # every leg judged, for the list below
            damaged = g.damaged()
            say(f"Run {run} has ended ({info.get('conclusion')}{', published again' if republished else ''}). "
                f"Damaged regions, kept at their previous packs: {', '.join(damaged) or 'none'}.")
            if rebuild and damaged:
                time.sleep(120)
                if wait_for_no_pending(repo, say):
                    dispatch(repo, {"regions": " ".join(damaged), "force": True}, say)
            result = "done"
            break
        time.sleep(POLL_SECONDS)
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## Watch of run {run}\n\n")
            for region, why in sorted(g.judged.items()):
                if why:
                    f.write(f"- {region}: {'; '.join(why)}{' (artifact deleted now)' if region in g.deleted else ''}\n")
            f.write(f"\n{len(g.judged)} build legs judged; result: {result}.\n")
    return result


def main(argv=None):
    """The command line (see the module docstring)."""
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("watch")
    w.add_argument("--run", required=True)
    w.add_argument("--repo", required=True)
    w.add_argument("--max-minutes", type=float, default=340)
    w.add_argument("--rebuild", action="store_true")
    a = p.parse_args(argv)
    result = watch(a.repo, a.run, a.max_minutes, a.rebuild, summary=os.environ.get("GITHUB_STEP_SUMMARY"))
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"result={result}\n")
    print(f"result={result}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
