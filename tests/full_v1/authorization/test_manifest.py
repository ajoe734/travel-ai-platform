import pytest

from services.authorization.errors import AuthorizationError
from services.authorization.service import _validate_scope_manifest_matches_payload


@pytest.mark.parametrize("change", [{"account": "other"}, {"resource_revision": 2}, {"extra": True}])
def test_display_binds_every_field(change):
    item = dict(item_id="refund", operation="refund.create", account="original", resource_revision=1)
    display = dict(operation=item["operation"], manifest_items=[item])
    with pytest.raises(AuthorizationError):
        _validate_scope_manifest_matches_payload([{**item, **change}], display)
