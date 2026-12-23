from llm_preflight import model_data


def test_bundled_file_passes_the_overlay_validator():
    retirements, prices = model_data.parse_document(model_data.bundled_text())

    assert retirements == model_data.BUNDLED_RETIREMENTS
    assert prices == model_data.BUNDLED_PRICES
