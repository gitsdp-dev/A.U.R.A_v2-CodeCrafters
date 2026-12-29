"""A.U.R.A. Advanced Vision System & Universal Computer-Use Engine."""

from core.vision.action_executor import (
    ActionExecutionResult,
    InputDriver,
    PyAutoGUIDriver,
    VisionActionExecutor,
)
from core.vision.action_validator import (
    ALLOWED_BUTTONS,
    ALLOWED_SCROLL_DIRECTIONS,
    SUPPORTED_ACTIONS,
    ActionValidationError,
    VisionAction,
    validate_action,
)
from core.vision.backends import GeminiVisionBackend, LocalVisionBackend, VisionBackend
from core.vision.capture import (
    DesktopCapturer,
    capture_desktop_frame,
    get_active_window_info,
    get_virtual_screen_bounds,
)
from core.vision.image_processor import (
    CoordinateMapper,
    FrameDiff,
    ProcessedFrame,
    compute_frame_diff,
    process_screenshot,
    wait_for_screen_stable,
)
from core.vision.intents import match_computer_use_intent, match_vision_intent
from core.vision.models import (
    VisionCapability,
    VisionImage,
    VisionIntent,
    VisionResult,
    VisionSource,
    VisionTaskType,
)
from core.vision.permissions import VisionPermissionDeniedError, VisionPermissionManager
from core.vision.privacy_manager import (
    CLOUD_TRANSMISSION_DISCLOSURE,
    CloudVisionDisabledError,
    FrameBuffer,
    PrivacyStats,
    VisionPrivacyManager,
    find_sensitive_ui_regions,
    get_privacy_manager,
    is_sensitive_window,
    redact_image_regions,
    redact_sensitive_text,
    redact_text_secrets_in_image,
)
from core.vision.router import VisionRouter
from core.vision.service import VisionService, get_vision_service
from core.vision.session_manager import (
    SessionConflictError,
    SessionStatus,
    VisionSession,
    VisionSessionManager,
    get_vision_session_manager,
)
from core.vision.task_loop import (
    ButlerNarrator,
    ComputerUseResult,
    VisionTaskLoop,
    extract_target_app,
)
from core.vision.task_memory import TaskMemory, TaskStepRecord
from core.vision.verification import (
    ActionVerification,
    CompletionVerification,
    verify_action_effect,
    verify_task_completion,
)
from core.vision.visual_agent import (
    AgentDecision,
    GeminiVisualAgent,
    VisualAgentError,
)

__all__ = [
    "ALLOWED_BUTTONS",
    "ALLOWED_SCROLL_DIRECTIONS",
    "CLOUD_TRANSMISSION_DISCLOSURE",
    "SUPPORTED_ACTIONS",
    "ActionExecutionResult",
    "ActionValidationError",
    "ActionVerification",
    "AgentDecision",
    "CloudVisionDisabledError",
    "CompletionVerification",
    "ComputerUseResult",
    "CoordinateMapper",
    "FrameBuffer",
    "FrameDiff",
    "GeminiVisionBackend",
    "GeminiVisualAgent",
    "InputDriver",
    "LocalVisionBackend",
    "PrivacyStats",
    "ProcessedFrame",
    "PyAutoGUIDriver",
    "SessionConflictError",
    "SessionStatus",
    "TaskMemory",
    "TaskStepRecord",
    "VisionAction",
    "VisionActionExecutor",
    "VisionBackend",
    "VisionCapability",
    "VisionImage",
    "VisionIntent",
    "VisionPermissionDeniedError",
    "VisionPermissionManager",
    "VisionPrivacyManager",
    "VisionResult",
    "VisionRouter",
    "VisionService",
    "VisionSession",
    "VisionSessionManager",
    "VisionSource",
    "VisionTaskLoop",
    "VisionTaskType",
    "VisualAgentError",
    "capture_desktop_frame",
    "compute_frame_diff",
    "get_privacy_manager",
    "get_virtual_screen_bounds",
    "get_vision_service",
    "get_vision_session_manager",
    "match_computer_use_intent",
    "match_vision_intent",
    "process_screenshot",
    "redact_sensitive_text",
    "validate_action",
    "verify_action_effect",
    "verify_task_completion",
    "wait_for_screen_stable",
]
