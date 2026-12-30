"""geomsu: an acceptance desk that checks finished work instead of believing it."""

from .board import Board, BoardError
from .contract import ContractError

__version__ = "0.1.1"
__all__ = ["Board", "BoardError", "ContractError", "__version__"]
