import subprocess
import sys
from pathlib import Path

from llm_preflight import model_data


def test_bundled_file_passes_the_overlay_validator(snapshot_review_day):
    retirements, prices = model_data.parse_document(
        model_data.bundled_text(), today=snapshot_review_day
    )

    assert retirements == model_data.BUNDLED_RETIREMENTS
    assert prices == model_data.BUNDLED_PRICES


_COUNT_PARSES = """
import json
import subprocess
import sys
texts = []
real = json.loads
json.loads = lambda text, **kwargs: texts.append(text) or real(text, **kwargs)
import llm_preflight.pricing
from llm_preflight import model_data
print(texts.count(model_data.bundled_text()))
"""


def test_models_data_is_parsed_once():
    # A fresh interpreter: the module under test parses when first imported.
    completed = subprocess.run(
        [sys.executable, "-c", _COUNT_PARSES],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(__file__).resolve().parent.parent,
    )

    assert completed.stdout == "1\n"
