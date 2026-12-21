"""Code-level static verification (Anchor codegen, hole purity, O3 data guards, MIR refinement)."""

from .ast_purity import AstHolePurityPlugin, lint_filled, scan_filled_crate
from .holes import (
    BOUNDED_LOOP_HINT_RE,
    HOLE_MARKER_RE,
    HoleFill,
    RUSTC_ERROR_SPAN_RE,
    SID_ANNOTATION_RE,
    SPAN_FILE_LINE_RE,
    SPAN_LINE_RE,
    TYPE_HOLE_MARKER_RE,
    TYPE_HOLE_PLACEHOLDER_RE,
    attribute_span_to_hole,
    augment_codegen_map_with_hole_ranges,
    codegen,
    fill_holes,
    fill_holes_marked,
    fill_prompt,
    fill_type_holes_marked,
    fn_hole_meta_index,
    fn_holes_of,
    holes_of,
    list_src_rs_files,
    o3_obligations_of,
    parse_fill,
    type_holes_of,
)
from .mir_refinement import SpnMirRefinementPlugin
from .o3_data_guard import O3DataGuardPlugin
from .rust_lexer import strip_rust_comments_and_literals
from .verifier import (
    CompositeStaticVerifier,
    StaticVerificationReport,
    StaticVerifierPlugin,
    StaticViolation,
)

MirRefinementPlugin = SpnMirRefinementPlugin

__all__ = [
    "AstHolePurityPlugin",
    "BOUNDED_LOOP_HINT_RE",
    "CompositeStaticVerifier",
    "HOLE_MARKER_RE",
    "HoleFill",
    "MirRefinementPlugin",
    "O3DataGuardPlugin",
    "RUSTC_ERROR_SPAN_RE",
    "SID_ANNOTATION_RE",
    "SPAN_FILE_LINE_RE",
    "SPAN_LINE_RE",
    "SpnMirRefinementPlugin",
    "StaticVerificationReport",
    "StaticVerifierPlugin",
    "StaticViolation",
    "TYPE_HOLE_MARKER_RE",
    "TYPE_HOLE_PLACEHOLDER_RE",
    "attribute_span_to_hole",
    "augment_codegen_map_with_hole_ranges",
    "codegen",
    "fill_holes",
    "fill_holes_marked",
    "fill_prompt",
    "fill_type_holes_marked",
    "fn_hole_meta_index",
    "fn_holes_of",
    "holes_of",
    "lint_filled",
    "list_src_rs_files",
    "o3_obligations_of",
    "parse_fill",
    "scan_filled_crate",
    "strip_rust_comments_and_literals",
    "type_holes_of",
]
