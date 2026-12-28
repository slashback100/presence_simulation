import pytest
@pytest.fixture(autouse=True)
def _custom(recorder_mock, enable_custom_integrations):
    yield
