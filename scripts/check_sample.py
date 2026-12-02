"""Exercise the Reading 01 entry point on a one-page synthetic PDF."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


SKILL = Path(__file__).resolve().parents[1]
SENTENCE = "The synthetic sample contains three observations."


def check_sample(run):
    import fitz

    pdf = run / "sample.pdf"
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((72, 72), "Synthetic Observations", fontsize=18)
        page.insert_text((72, 120), SENTENCE)
        document.save(pdf)

    case = run / "case.json"
    case.write_text(json.dumps({"case_id": "portable-sample", "pdf": pdf.name}), encoding="utf-8")
    output = run / "output"
    scratch = run / "tmp"
    scratch.mkdir()
    env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch), TMPDIR=str(scratch),
               PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    runner = [sys.executable, "-B", str(SKILL / "scripts" / "run_case.py"),
              "--case", str(case), "--out", str(output)]
    commands = [
        ("01-parse.log", runner + ["--work", str(run / "work"), "--ocr", "off"]),
        ("02-validate.log", runner + ["--validate-result"]),
    ]
    recorded = []
    for name, command in commands:
        with (run / name).open("wb") as log:
            result = subprocess.run(command, cwd=run, env=env, stdout=log, stderr=subprocess.STDOUT)
        recorded.append({"argv": command, "cwd": str(run), "exit_code": result.returncode, "log": name})
        (run / "commands.json").write_text(json.dumps(recorded, indent=2) + "\n", encoding="utf-8")
        result.check_returncode()

    result = json.loads((output / "result.json").read_text(encoding="utf-8"))
    if (result["case_id"] != "portable-sample"
            or result["status"]["state"] != "success"
            or result["status"]["pages_parsed"] != 1):
        raise ValueError("Expected a complete one-page synthetic result")
    if not any(SENTENCE in block["text"] and block["page"] == 1
               and len(block["bbox"]) == 4 and block["bbox"][0] < block["bbox"][2]
               and block["bbox"][1] < block["bbox"][3]
               for block in result["evidence"]["block_index"]):
        raise ValueError("Expected the sample sentence with a page and nonempty bounding box")
    for name in ("pages/page_001.txt", "document.md"):
        if SENTENCE not in (output / name).read_text(encoding="utf-8"):
            raise ValueError(f"Sample sentence missing from {name}")
    if not (output / "document.json").is_file():
        raise ValueError("Structured document export missing")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_directory", type=Path, help="New directory outside the Skill")
    args = parser.parse_args()
    run = args.run_directory.resolve()
    if run == SKILL or SKILL in run.parents or run.exists():
        parser.error("run_directory must be a new directory outside the Skill")
    run.mkdir(parents=True)
    log = run / "sample-check.log"
    exit_file = run / "sample-check.exit"
    try:
        check_sample(run)
    except Exception as error:
        log.write_text(f"FAIL: {error}\n", encoding="utf-8")
        exit_file.write_text("1\n", encoding="utf-8")
        print(f"Synthetic check failed. See {log}", file=sys.stderr)
        return 1
    log.write_text("PASS: one synthetic page, valid contract, page and bbox evidence, and exports.\n",
                   encoding="utf-8")
    exit_file.write_text("0\n", encoding="utf-8")
    print(f"Synthetic check passed. See {log}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
