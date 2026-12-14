"""Project an official PARE trace through the original human-review renderer."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("trace", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    root = args.snapshot.resolve(strict=True)
    if root.name != "pare-261149914a9e9dcacb12de620575c691d50e3c2e":
        raise ValueError("select the pinned PARE snapshot")
    trace = args.trace.resolve(strict=True)
    if args.out.resolve().is_relative_to(trace.parent):
        raise ValueError("write projected items in a new evidence directory")
    sys.path.insert(0, str(root))
    import dotenv

    dotenv.load_dotenv = lambda *args, **kwargs: False
    from pare.annotation.models import Sample
    from pare.trajectory.trace_parser import extract_decision_points

    rows = []
    for point in extract_decision_points(trace, "blinded", "blinded"):
        rendered = Sample(**point.to_sample_dict()).to_api_response(0, 1)
        cutoffs = [index for index, message in enumerate(rendered.messages) if message.msg_type == "proposal"]
        if not cutoffs:
            raise ValueError("no pre-decision proposal in rendered sample")
        messages = [message.model_dump(mode="json") for message in rendered.messages[:cutoffs[-1] + 1]]
        rows.append({"sample_id": rendered.sample_id, "scenario_context": rendered.scenario_context,
                     "messages": messages})
    if not rows:
        raise ValueError("no native PARE proposal-decision pairs")
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump({"source_trace_sha256": sha256(trace.read_bytes()).hexdigest(), "items": rows},
                  stream, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
