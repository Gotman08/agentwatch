"""Tests AgentWatch.

# ! Isolation : les tests n'importent jamais les rollouts Codex ni les transcripts Claude Code reels de la machine.
#   Le rattrapage automatique avant `sessions`, `report`, `trends` et `compare` (actif par defaut en usage reel) est
#   coupe ici ; les tests des importeurs l'exercent sur des journaux synthetiques et des dossiers dedies.
"""

from agentwatch import config as _config

_config.DEFAULTS["rollouts"]["auto_import"] = False
_config.DEFAULTS["transcripts"]["auto_import"] = False
