"""Expose the CNB website QR login flow as a parser platform."""

from typing import ClassVar

from ...config import PluginConfig
from ...models import Platform
from ..base import BaseParser
from .login import CNBLogin, CNBLoginProvider


class CNBParser(BaseParser):
    """Provide CNB website QR login without content parsing handlers."""

    platform: ClassVar[Platform] = Platform("cnb", "CNB")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        login = CNBLogin(config, CNBLoginProvider)
        self.login_flow = login.run
        self.check_login = login.check
