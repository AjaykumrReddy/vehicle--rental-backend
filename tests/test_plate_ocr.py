from main_app.plate_ocr import compare, normalize, plates_in_text


def test_normalize_strips_spacing_and_case():
    assert normalize("ka 05 mx-1234") == "KA05MX1234"


def test_reads_a_standard_plate():
    assert "KA05MX1234" in plates_in_text("KA 05 MX 1234")


def test_fixes_o_for_zero_in_digit_positions():
    assert "KA05MX1234" in plates_in_text("KAO5 MX 1234")


def test_ignores_text_that_is_not_a_plate():
    assert plates_in_text("MARUTI SUZUKI SWIFT VXI") == []


def test_rejects_unknown_state_codes():
    assert plates_in_text("ZZ 05 MX 1234") == []


def test_compare_match_close_mismatch_unreadable():
    assert compare("KA05MX1234", ["KA05MX1234"])["status"] == "match"
    assert compare("KA05MX1234", ["KA05MX1284"])["status"] == "close"
    assert compare("KA05MX1234", ["MH12AB9999"])["status"] == "mismatch"
    assert compare("KA05MX1234", [])["status"] == "unreadable"
