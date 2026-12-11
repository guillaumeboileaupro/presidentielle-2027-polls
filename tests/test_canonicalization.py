from presidentielle2027.extraction.canonicalization import (
    canonicalize_candidate_fields,
    canonicalize_polling_company,
    is_generic_bloc_label,
)


def test_candidate_aliases_are_canonicalized() -> None:
    assert canonicalize_candidate_fields("Bardella", "RN", None)[0] == "Jordan Bardella"
    assert canonicalize_candidate_fields("Jean-Luc Mélenchon", "LFI", None)[0] == "Jean-Luc Mélenchon"
    assert canonicalize_candidate_fields("Edouard Philippe", "HOR", None)[0] == "Édouard Philippe"


def test_polling_company_footnotes_and_typographic_variants_are_canonicalized() -> None:
    assert canonicalize_polling_company("Cluster17[m]") == "Cluster17"
    assert canonicalize_polling_company(" Cluster 17 ") == "Cluster17"
    assert canonicalize_polling_company("Harris-Interactive") == "Harris Interactive"
    assert canonicalize_polling_company("Harris[g]") == "Harris Interactive"
    assert canonicalize_polling_company("Ifop[f]") == "Ifop"
    assert canonicalize_polling_company("Ifop/Hexagone") == "Ifop/Hexagone"


def test_ps_pp_candidates_are_split_back_to_their_actual_party() -> None:
    _, glucksmann_party, _ = canonicalize_candidate_fields("Glucksmann", "PS-PP", None)
    _, hollande_party, _ = canonicalize_candidate_fields("Hollande", "PS-PP", None)
    _, faure_party, _ = canonicalize_candidate_fields("Faure", "PS-PP", None)
    _, vallaud_party, _ = canonicalize_candidate_fields("Vallaud", "PS-PP", None)

    assert glucksmann_party == "PP"
    assert hollande_party == "PS"
    assert faure_party == "PS"
    assert vallaud_party == "PS"


def test_generic_bloc_labels_are_identified() -> None:
    assert is_generic_bloc_label("RN") is True
    assert is_generic_bloc_label("ENS") is True
    assert is_generic_bloc_label("Bardella") is False


def test_candidate_party_aliases_and_family_aliases_are_normalized() -> None:
    _, party, family = canonicalize_candidate_fields("Marine Tondelier", "EELV", "greens")
    assert party == "EELV"
    assert family == "écologistes"

    _, party, family = canonicalize_candidate_fields("François Bayrou", "MODEM", "centre_left")
    assert party == "MoDem"
    assert family == "centre_gauche"


def test_all_ecologist_party_aliases_use_eelv() -> None:
    for alias in ("LE", "EELV", "Les Écologistes", "Europe Écologie Les Verts"):
        _, party, family = canonicalize_candidate_fields("Marine Tondelier", alias, "green")
        assert party == "EELV"
        assert family == "écologistes"


def test_epr_bucket_is_split_back_to_candidate_party() -> None:
    _, philippe_party, _ = canonicalize_candidate_fields("Édouard Philippe", "EPR", "centre")
    _, attal_party, _ = canonicalize_candidate_fields("Gabriel Attal", "Ensemble pour la République", "centre")

    assert philippe_party == "HOR"
    assert attal_party == "RE"


def test_wiki_party_defaults_override_noisy_presidential_buckets() -> None:
    _, bardella_party, _ = canonicalize_candidate_fields("Jordan Bardella", "UDR", "droite_nationale")
    _, glucksmann_party, _ = canonicalize_candidate_fields("Raphaël Glucksmann", "NFP", "centre_gauche")

    assert bardella_party == "RN"
    assert glucksmann_party == "PP"


def test_final_party_normalization_can_drop_or_rewrite_noisy_codes() -> None:
    _, party_div, family_div = canonicalize_candidate_fields("Candidat inconnu", "DIV", "other")
    _, party_psdvg, family_psdvg = canonicalize_candidate_fields("Candidat inconnu", "PS/DVG", None)

    assert party_div is None
    assert family_div == "other"
    assert party_psdvg == "PS"
    assert family_psdvg == "centre_gauche"


def test_lisnard_and_nouvelle_energie_are_canonical_right() -> None:
    assert canonicalize_candidate_fields("Lisnard", "NE", None) == ("David Lisnard", "NE", "droite")
    assert canonicalize_candidate_fields("David Lisnard", None, None) == ("David Lisnard", "NE", "droite")
    assert canonicalize_candidate_fields("David Lisnard", "Nouvelle Énergie", None)[1] == "NE"


def test_nouvelle_energie_color_is_readable_under_white_text() -> None:
    """The Wikipedia table writes the top-two scores in white on the party color (WCAG AA >= 4.5)."""
    from presidentielle2027.dashboard.colors import get_political_color

    def luminance(color: str) -> float:
        channels = [int(color[index : index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    color = get_political_color("NE", "droite")
    assert color not in {get_political_color("LR"), get_political_color(None, "droite")}
    assert 1.05 / (luminance(color) + 0.05) >= 4.5
