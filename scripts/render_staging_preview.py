"""Build the local Session 07 sample planner from paired staging evidence."""

import argparse
import json
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / ".omx/state/product52"
OUTPUT = ROOT / ".omx/state/preview54/public/index.html"
PRODUCT_SHA = "5a6258b23a705dd4c679d236c4519374bdf8aaffcb7568159159d46700a6bffe"
WORKFLOW_SHA = "684545c780bcf507a200b8a4774d15a046ec690ac6de87950c4a82b512d5073b"


def render(raw: bytes, workflow: dict[str, object], expected_digest: str) -> str:
    if sha256(raw).hexdigest() != expected_digest:
        raise ValueError("Product digest mismatch")
    product = json.loads(raw)
    identity = product.pop("workflow_id")
    if identity != workflow["workflow_id"] or product != workflow["product"]:
        raise ValueError("Unrelated workflow evidence")
    data = {
        "title": product["title"],
        "workflow": identity,
        "tabs": product["facts"]["databases"],
        "variants": product["variants"],
        "hubs": product["home_dashboard"]["hubs"],
    }
    template = Path(__file__).with_name("staging_preview") / "planner.html"
    payload = json.dumps(data).replace("<", r"\u003c")
    return template.read_text(encoding="utf-8").replace("__DATA__", payload)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--product", type=Path, help="path to the exported product JSON")
    parser.add_argument("--workflow", type=Path, help="path to the paired workflow JSON")
    parser.add_argument("--product-sha256", help="independently recorded product digest")
    parser.add_argument("--workflow-sha256", help="independently recorded workflow digest")
    parser.add_argument("--output", type=Path, help="new HTML file to create")
    args = parser.parse_args()

    evidence_options = (args.product, args.workflow, args.product_sha256, args.workflow_sha256)
    if any(option is not None for option in evidence_options) and (
        not all(evidence_options) or args.output is None
    ):
        parser.error(
            "provide --product, --workflow, --product-sha256, "
            "--workflow-sha256 and --output together"
        )

    product = args.product or SOURCE / "product.json"
    workflow = args.workflow or SOURCE / "workflow.json"
    product_digest = args.product_sha256 or PRODUCT_SHA
    workflow_digest = args.workflow_sha256 or WORKFLOW_SHA
    output = args.output or OUTPUT
    try:
        evidence = workflow.read_bytes()
        if sha256(evidence).hexdigest() != workflow_digest.lower():
            raise ValueError("Workflow digest mismatch")
        page = render(product.read_bytes(), json.loads(evidence), product_digest.lower()).encode()
        output.parent.mkdir(exist_ok=True, parents=True)
        try:
            with output.open("xb") as destination:
                destination.write(page)
        except FileExistsError:
            if args.output is not None or not output.is_file() or output.read_bytes() != page:
                raise ValueError(f"Output already exists: {output}") from None
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(sha256(page).hexdigest())


if __name__ == "__main__":
    main()
