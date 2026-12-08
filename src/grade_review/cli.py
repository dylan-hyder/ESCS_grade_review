"""Command line entry point: `grade-review <command>`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .bb_auth import get_client, interactive_login
from .blackboard import BlackboardError, match_term
from .config import load_config
from .rollup import approval_markdown
from .schema import COLUMNS
from .bridge import BridgeError
from .sharepoint import SharePoint, SharePointError
from .sync import collect, push_to_sharepoint, write_csv
from .terms import parse_term


def cmd_login(args) -> None:
    cfg = load_config(args.config)
    client = interactive_login(cfg)
    me = client.whoami(cfg.blackboard.username)
    print(f"Logged in to Blackboard as {me.get('userName')}. Session saved.")


def cmd_terms(args) -> None:
    cfg = load_config(args.config)
    client = get_client(cfg)
    for t in sorted(client.terms(), key=lambda t: t.name):
        print(f"{t.name:40}  externalId={t.external_id:20}  id={t.id}")


def cmd_bridge_test(args) -> None:
    cfg = load_config(args.config)
    sp = SharePoint(cfg)
    web = sp.ping()
    print(f"Bridge works: connected to site '{web.get('Title')}' ({web.get('Url')}).")


def cmd_setup_list(args) -> None:
    cfg = load_config(args.config)
    sp = SharePoint(cfg)
    created, added = sp.setup(COLUMNS)
    name = cfg.sharepoint.list_name
    print(f"Created list '{name}'." if created else f"List '{name}' exists.")
    print(f"Added {len(added)} column(s){': ' + ', '.join(added) if added else ''}.")


def _scope(client, args):
    """None = Ultra's Current Courses (the default); --term picks a specific term instead."""
    if not args.term:
        print("Courses: Current Courses")
        return None
    term = match_term(client.terms(), args.term)
    print(f"Courses: term {term.name} ({term.external_id})")
    return term


def cmd_sync(args) -> None:
    cfg = load_config(args.config)
    client = get_client(cfg)
    records = collect(client, cfg, _scope(client, args), progress=lambda m: print("  " + m))
    no_director = [r for r in records if not r.course_director_email]
    print(f"\nFound {len(records)} course(s); {len(no_director)} need a course director assigned.")
    for r in records:
        sections = ", ".join(c.course_id for c in r.courses)
        print(f"  {r.term.id:6} {r.key:14} {len(r.courses)} section(s): {sections}")
    for r in no_director:
        print(f"  ! {r.key}: no course director: {r.instructors_text or 'no instructors found'}")
    for r in records:
        for note in r.notes:
            print(f"  ! {r.key}: {note}")

    if args.csv:
        print(f"\nWrote {write_csv(records, args.csv)}")
        return

    print()
    push_to_sharepoint(SharePoint(cfg), records, dry_run=args.dry_run)
    print("Dry run: nothing written." if args.dry_run else "Done.")


def cmd_rollup(args) -> None:
    """Build one course's roll-up locally (no SharePoint)."""
    from .worker import build_review

    cfg = load_config(args.config)
    client = get_client(cfg)
    records = collect(client, cfg, _scope(client, args), only_key=args.course)
    if not records:
        raise BlackboardError(f"No course matching {args.course!r}. Run `sync --csv` to see the course keys.")
    if len(records) > 1:
        raise BlackboardError(f"{args.course!r} is in several terms ({', '.join(r.term.name for r in records)}); add --term.")
    rec = records[0]
    term = parse_term(rec.term.name)
    if term is None:
        raise ValueError(f"Can't interpret term {rec.term.name!r}; check [blackboard] term_codes in config.toml.")
    car_path = Path(args.car) if args.car else None
    out = build_review(
        client, cfg,
        term=term,
        course_code=rec.key,
        course_name=rec.courses[0].name,
        course_pks=[c.pk for c in rec.courses],
        section_labels=[c.course_id for c in rec.courses],
        car_bytes=car_path.read_bytes() if car_path else None,
        car_filename=car_path.name if car_path else "",
        instructors=[p.display_name for p in rec.instructors],
        course_director=", ".join(p.display_name for p in rec.course_directors),
        comments=args.comments or "",
        percent_column=args.percent_column or "",
    )
    dest = Path(args.out) / out.folder
    dest.mkdir(parents=True, exist_ok=True)
    (dest / out.pdf_name).write_bytes(out.pdf)
    (dest / out.csv_name).write_bytes(out.csv)
    (dest / "approval_summary.md").write_text(approval_markdown(out.rollup, bb_url=rec.course_urls[0]), encoding="utf-8")

    s = out.rollup.summary
    print(f"{out.rollup.title}: {s.n} students, mean {s.mean or 0:.2f}%, GPA {s.avg_gpa or 0:.3f}")
    for w in out.rollup.warnings:
        print(f"  ! {w}")
    print(f"Wrote {dest}  (contains student grades: keep it off shared drives and out of git)")


def cmd_worker(args) -> None:
    from .worker import Worker

    cfg = load_config(args.config)
    get_client(cfg)  # log in interactively up front if needed
    worker = Worker(cfg)
    if args.once or args.item:
        print(f"Processed {worker.run_once(args.item)} course(s).")
    else:
        worker.run_forever()


def cmd_serve(args) -> None:
    import ipaddress

    from waitress import serve

    from .webapp import create_app

    cfg = load_config(args.config)
    host = args.host
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if cfg.app.auth == "dev" and not loopback:
        raise ValueError("app.auth = \"dev\" lets anyone pick who they are, so it only runs on 127.0.0.1. "
                         "Use auth = \"header\" behind a CAC-checking proxy to serve other computers.")
    app = create_app(cfg)
    print(f"Grade review app: http://{host}:{args.port}  (Ctrl+C to stop)")
    serve(app, host=host, port=args.port, threads=8)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="grade-review", description="Departmental grade review automation")
    p.add_argument("--config", help="path to config.toml (default: ./config.toml)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("login", help="log in to Blackboard in a browser window and save the session").set_defaults(func=cmd_login)
    sub.add_parser("terms", help="list Blackboard terms").set_defaults(func=cmd_terms)
    sub.add_parser("bridge-test", help="check the OneDrive + Power Automate bridge to SharePoint").set_defaults(func=cmd_bridge_test)
    sub.add_parser("setup-list", help="create/upgrade the SharePoint tracker list").set_defaults(func=cmd_setup_list)

    s = sub.add_parser("sync", help="pull Current Courses from Blackboard into the tracker list")
    s.add_argument("--term", help='optional: a specific (past) term instead of Current Courses')
    s.add_argument("--csv", metavar="PATH", help="write a CSV instead of updating SharePoint")
    s.add_argument("--dry-run", action="store_true", help="show SharePoint changes without writing them")
    s.set_defaults(func=cmd_sync)

    r = sub.add_parser("rollup", help="build one course's roll-up PDF + gradebook CSV locally")
    r.add_argument("--course", required=True, help="course key, e.g. CS471")
    r.add_argument("--term", help="optional: a specific (past) term instead of Current Courses")
    r.add_argument("--car", help="path to the course's most recent CAR (PDF) for the historical trend")
    r.add_argument("--percent-column", help="name of the gradebook's percentage column, e.g. \"Final Grade\"")
    r.add_argument("--comments", help="course director comments to include")
    r.add_argument("--out", default="output", help="output folder (default: ./output, git-ignored)")
    r.set_defaults(func=cmd_rollup)

    w = sub.add_parser("worker", help="process submitted courses from SharePoint (runs until stopped)")
    w.add_argument("--once", action="store_true", help="process what's waiting, then exit")
    w.add_argument("--item", help="process one list item id now, whatever its status")
    w.set_defaults(func=cmd_worker)

    v = sub.add_parser("serve", help="run the review web app")
    v.add_argument("--host", default="127.0.0.1", help="address to listen on (default: this computer only)")
    v.add_argument("--port", type=int, default=8000)
    v.set_defaults(func=cmd_serve)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except (BlackboardError, BridgeError, SharePointError, FileNotFoundError, ValueError, RuntimeError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
