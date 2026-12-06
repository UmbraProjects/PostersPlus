"""TV and movie TMDB ids share one number space: TV 713 (Chappelle's Show)
must not inherit movie 713's (The Piano) Palme d'Or."""
from discovery import extract_discovery_meta


def _meta(media_type):
    return extract_discovery_meta(
        {"id": 713}, media_type=media_type, award_wins=[], award_noms=[],
        trending_rank=None, tmdb_id=713,
    )


def test_movie_713_is_the_piano_and_keeps_its_palme():
    assert _meta("movie").festival_label == "Palme d'Or"


def test_tv_713_is_chappelles_show_and_gets_no_festival():
    assert _meta("tv").festival_label is None
    assert _meta("series").festival_label is None
