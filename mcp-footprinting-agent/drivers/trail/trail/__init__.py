"""TRAIL — footprint calling that separates bias, scale and detectability.

Working name. Three departures from the surveyed callers:
  1. a SHARED, assay-conditioned k-mer bias model (fit once, reuse) so bias
     correction is affordable at the depths where bias-free callers over-call;
  2. multi-scale protection COUPLED across scales, so nested structure resolves
     to one call rather than several;
  3. explicit per-locus detectability, so low-power loci are reported as
     undetermined instead of being silently called or missed.
"""
__version__ = "0.1.0"
