"""A.U.R.A. Vision Scan — real-time camera object & component analysis engine."""

from core.vision.object_scan.annotation_engine import (
    OverlayAnnotation,
    build_overlay_annotations,
    hit_test_annotation,
)
from core.vision.object_scan.connection_graph import (
    ConnectionGraph,
    EDGE_COLORS,
    EdgeStyle,
    style_for_edge,
)
from core.vision.object_scan.engineering_schema import (
    ConnectionEdge,
    ConnectionType,
    CutoutSpec,
    DimensionEstimate,
    EngineeringAssembly,
    EngineeringComponent,
    EvidenceClass,
    GeometrySpec,
    SUPPORTED_PRIMITIVES,
    SpecItem,
    load_engineering_assembly_dict,
    validate_engineering_assembly,
)
from core.vision.object_scan.multiview_scanner import (
    MultiViewSession,
    ViewAngle,
    ViewObservation,
)
from core.vision.object_scan.parametric_cad_engine import (
    UniversalCadModel,
    build_universal_cad_model,
    export_cad_package,
)
from core.vision.object_scan.universal_analyzer import (
    UniversalEngineeringAnalyzer,
    build_offline_fallback_assembly,
)
from core.vision.object_scan.cad_blueprint import (
    CadAssembly,
    CadPart,
    build_cad_assembly,
    compile_parametric_cad,
    mesh_to_cad_assembly,
)
from core.vision.object_scan.model_fetcher import (
    fetch_cad_model_async,
    fetch_public_cad_model,
)
from core.vision.object_scan.camera_manager import (
    CameraError,
    CameraFrame,
    CameraManager,
    SUPPORTED_RESOLUTIONS,
    detect_available_cameras,
)
from core.vision.object_scan.component_recognizer import (
    build_safety_notes,
    ensure_component_function,
    get_educational_internal_structure,
)
from core.vision.object_scan.datasheet_lookup import list_supported_parts, lookup_part
from core.vision.object_scan.frame_processor import (
    FrameMetrics,
    compute_brightness_score,
    compute_frame_hash,
    compute_frame_signature,
    compute_scene_change_score,
    compute_sharpness_score,
    crop_region,
    evaluate_frame_metrics,
    prepare_for_ai,
    select_best_frame,
)
from core.vision.object_scan.intents import VisionScanIntent, match_vision_scan_intent
from core.vision.object_scan.models import (
    BoundingBox,
    CandidateRegion,
    DetectedComponent,
    DetectedObject,
    InternalLayer,
    InternalStructureGuide,
    ScanAnalysisResult,
    ScanMode,
    ScanState,
    SpecificationEntry,
    VerificationStatus,
    parse_location_box,
    parse_verification_status,
    validate_analysis_payload,
)
from core.vision.object_scan.object_detector import LocalObjectDetector
from core.vision.object_scan.object_tracker import ObjectTracker, TargetFollower
from core.vision.object_scan.ocr_engine import LocalOcrEngine, OcrResult
from core.vision.object_scan.privacy_manager import (
    OBJECT_SCAN_PRIVACY_DISCLOSURE,
    ScanPrivacyManager,
)
from core.vision.object_scan.resistor_decoder import (
    ResistorDecodeResult,
    decode_color_bands,
    decode_smd_code,
    detect_and_decode_from_roi,
    format_ohms,
)
from core.vision.object_scan.scan_session import (
    ScanSnapshot,
    VisionScanSession,
    get_scan_session,
)
from core.vision.object_scan.specification_reader import (
    SpecificationReader,
    decode_capacitor_code,
    parse_specs_from_marking_text,
)
from core.vision.object_scan.visual_analyzer import VisualAnalyzer

__all__ = [
    "ConnectionEdge",
    "ConnectionGraph",
    "ConnectionType",
    "CutoutSpec",
    "DimensionEstimate",
    "EDGE_COLORS",
    "EdgeStyle",
    "EngineeringAssembly",
    "EngineeringComponent",
    "EvidenceClass",
    "GeometrySpec",
    "MultiViewSession",
    "SUPPORTED_PRIMITIVES",
    "SpecItem",
    "UniversalCadModel",
    "UniversalEngineeringAnalyzer",
    "ViewAngle",
    "ViewObservation",
    "build_offline_fallback_assembly",
    "build_universal_cad_model",
    "export_cad_package",
    "load_engineering_assembly_dict",
    "style_for_edge",
    "validate_engineering_assembly",
    "BoundingBox",
    "CadAssembly",
    "CadPart",
    "CameraError",
    "CameraFrame",
    "CameraManager",
    "CandidateRegion",
    "DetectedComponent",
    "DetectedObject",
    "FrameMetrics",
    "InternalLayer",
    "InternalStructureGuide",
    "LocalObjectDetector",
    "LocalOcrEngine",
    "OBJECT_SCAN_PRIVACY_DISCLOSURE",
    "ObjectTracker",
    "TargetFollower",
    "OcrResult",
    "OverlayAnnotation",
    "ResistorDecodeResult",
    "SUPPORTED_RESOLUTIONS",
    "ScanAnalysisResult",
    "ScanMode",
    "ScanPrivacyManager",
    "ScanSnapshot",
    "ScanState",
    "SpecificationEntry",
    "SpecificationReader",
    "VerificationStatus",
    "VisionScanIntent",
    "VisionScanSession",
    "VisualAnalyzer",
    "build_cad_assembly",
    "build_overlay_annotations",
    "build_safety_notes",
    "compile_parametric_cad",
    "compute_brightness_score",
    "compute_frame_hash",
    "compute_frame_signature",
    "compute_scene_change_score",
    "compute_sharpness_score",
    "crop_region",
    "decode_capacitor_code",
    "decode_color_bands",
    "decode_smd_code",
    "detect_and_decode_from_roi",
    "detect_available_cameras",
    "ensure_component_function",
    "evaluate_frame_metrics",
    "fetch_cad_model_async",
    "fetch_public_cad_model",
    "format_ohms",
    "get_educational_internal_structure",
    "get_scan_session",
    "hit_test_annotation",
    "list_supported_parts",
    "lookup_part",
    "match_vision_scan_intent",
    "mesh_to_cad_assembly",
    "parse_location_box",
    "parse_specs_from_marking_text",
    "parse_verification_status",
    "prepare_for_ai",
    "select_best_frame",
    "validate_analysis_payload",
]
