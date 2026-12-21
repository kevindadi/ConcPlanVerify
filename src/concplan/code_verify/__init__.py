"""Code-level static verification (Anchor codegen, hole purity, O3 data guards, MIR refinement)."""

from .ast_purity import AstHolePurityPlugin, lint_filled
from .holes import (
    HoleFill,
    augment_codegen_map_with_hole_ranges,
    codegen,
    fill_holes,
    fill_holes_marked,
    fill_prompt,
    fill_type_holes_marked,
    fn_holes_of,
    holes_of,
    o3_obligations_of,
    parse_fill,
    type_holes_of,
)
from .o3_data_guard import O3DataGuardPlugin
from .rust_lexer import strip_rust_comments_and_literals
from .spn_mir import SpnMirRefinementPlugin
from .verifier import (
    CompositeStaticVerifier,
    StaticVerificationReport,
    StaticVerifierPlugin,
    StaticViolation,
)

__all__ = [
    "AstHolePurityPlugin",
    "CompositeStaticVerifier",
    "HoleFill",
    "O3DataGuardPlugin",
    "SpnMirRefinementPlugin",
    "StaticVerificationReport",
    "StaticVerifierPlugin",
    "StaticViolation",
    "augment_codegen_map_with_hole_ranges",
    "codegen",
    "fill_holes",
    "fill_holes_marked",
    "fill_prompt",
    "fill_type_holes_marked",
    "fn_holes_of",
    "holes_of",
    "lint_filled",
    "o3_obligations_of",
    "parse_fill",
    "strip_rust_comments_and_literals",
    "type_holes_of",
]
