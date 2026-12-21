import warnings

import pytest
from sqlalchemy.exc import SADeprecationWarning

from .app import audit, db


@pytest.mark.parametrize("empty", [[], ()])
def test_empty_activity_matches_nothing(article, empty):
    assert db.session.execute(audit.fetch_activity(article)).first() is not None
    with warnings.catch_warnings():
        warnings.simplefilter("error", SADeprecationWarning)
        assert db.session.execute(audit.fetch_activity(empty)).all() == []
