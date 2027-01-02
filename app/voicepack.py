"""Stable preference IDs and speeds for the bundled voices and Windows fallback."""

LINXI = 'mili-linxi'
SUQING = 'mili-suqing'
LUCHUAN = 'mili-luchuan'
BUILTIN = {LINXI: 'linxi', SUQING: 'suqing', LUCHUAN: 'luchuan'}
DEFAULT_RATE = 1
SPEEDS = {-5: .7, -2: .85, 0: 1., DEFAULT_RATE: 1.1, 2: 1.2, 5: 1.45}
SYSTEM = 'windows'
