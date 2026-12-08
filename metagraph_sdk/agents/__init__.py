"""Model providers and a multi-agent memory demonstration."""

from .chat import ChatMessage, ChatModel, ChatResult, GenerationMetadata, MockChatModel, ModelError, OllamaModel
from .roles import AgentRole, StepContext, demo_roles
from .workflow import AgentWorkflow, StepResult, WorkflowError, WorkflowResult

__all__ = [
    "AgentRole",
    "AgentWorkflow",
    "ChatMessage",
    "ChatModel",
    "ChatResult",
    "GenerationMetadata",
    "MockChatModel",
    "ModelError",
    "OllamaModel",
    "StepContext",
    "StepResult",
    "WorkflowError",
    "WorkflowResult",
    "demo_roles",
]
