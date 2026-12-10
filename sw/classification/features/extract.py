"""Feature-extractor dispatch by feature name.

main.py and the GUI's live classification request features by name; the
extractor that defines them is chosen here, so a saved model always
re-extracts with its own extractor. Mixing features from different extractors
in one model is rejected.
"""

from .conductance_S_to_features import (
    DEFAULTS as SETZ_DEFAULTS, conductance_S_to_features, feature_unit as setz_feature_unit,
)
from .device_features import DEFAULTS as DEVICE_DEFAULTS, FEATURE_UNITS as DEVICE_FEATURE_UNITS, device_ratios_to_features
from .features import DEVICE_RATIO_FEATURES, FEATURE_NAMES, GUI_DECOMPOSITION_FEATURES
from .gui_eda_to_features import DEFAULTS as GUI_DEFAULTS, FEATURE_UNITS as GUI_FEATURE_UNITS, gui_eda_to_features


def _extractor(feature_names):
    """(extractor, option defaults) for a set of requested feature names."""
    names = set(feature_names)
    if names and names <= set(GUI_DECOMPOSITION_FEATURES):
        return gui_eda_to_features, GUI_DEFAULTS
    if names and names <= set(DEVICE_RATIO_FEATURES):
        return device_ratios_to_features, DEVICE_DEFAULTS
    if names and names <= set(FEATURE_NAMES):
        return conductance_S_to_features, SETZ_DEFAULTS
    raise ValueError("Requested features mix extractors or do not exist: "
                     f"{sorted(names)}; available: {sorted(set(FEATURE_NAMES) | set(GUI_DECOMPOSITION_FEATURES) | set(DEVICE_RATIO_FEATURES))}")


def extract_features(data, feature_names, **options):
    """Extract the named features with the extractor that defines them."""
    extractor, _ = _extractor(feature_names)
    return extractor(data, feature_names=tuple(feature_names), **options)


def extraction_options(processing, feature_names=()):
    """Stored processing parameters filtered to the defining extractor's options.

    Without feature names the Setz extractor is assumed (its historical
    default). Metadata keys such as input_units are never returned.
    """
    _, defaults = _extractor(feature_names) if feature_names else (None, SETZ_DEFAULTS)
    return {key: value for key, value in processing.items() if key in defaults}


def feature_unit(name, processing):
    """Unit of one feature under the stored processing, whatever extractor defines it."""
    if name in GUI_FEATURE_UNITS:
        return GUI_FEATURE_UNITS[name]
    if name in DEVICE_FEATURE_UNITS:
        return DEVICE_FEATURE_UNITS[name]
    return setz_feature_unit(name, processing)
