"""Compatibility entry point for local scripts that used llm_manager.get_llm."""

from coach.config import settings
from coach.models.gateway import Gateway, unavailable
from coach.services.common import check_model


class LLMManager:
    def __init__(self):
        self.config = settings()
        self.gateway = Gateway(self.config)

    def get_llm(self, provider="openai", model_name=None):
        model = check_model(self.config, provider, model_name)
        if not self.config.text_ready:
            raise unavailable()
        return self.gateway._client(model, False)

    def get_available_models(self):
        return {"openai": list(self.config.models)} if self.config.text_ready else {}


llm_manager = LLMManager()
