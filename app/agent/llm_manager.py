from langchain_openai import ChatOpenAI
import os
from dotenv import load_dotenv

# 尝试导入Google模型
ChatGooglePalm = None

try:
    from langchain_community.chat_models import ChatGooglePalm
except ImportError:
    print("Warning: ChatGooglePalm not available, Google models will be disabled")

# 加载环境变量（override=True：.env 为准，避免 reloader 子进程继承父进程的陈旧变量）
load_dotenv(override=True)

class LLMManager:
    def __init__(self):
        self.models = {
            'openai': self._init_openai,
        }
        
        # 仅在Google模型可用时添加
        if ChatGooglePalm:
            self.models['google'] = self._init_google
            
        self.llm_instances = {}
    
    def _init_openai(self, model_name=None):
        """
        初始化OpenAI模型（支持第三方 OpenAI 兼容接口）
        """
        api_key = os.getenv('OPENAI_API_KEY')
        if not api_key:
            raise ValueError('OpenAI API key not found in environment variables')

        model_name = model_name or os.getenv('OPENAI_MODEL') or 'mimo-v2.6-pro'

        # 支持第三方 OpenAI 兼容接口（在 .env 中配置 OPENAI_BASE_URL）
        api_base = os.getenv('OPENAI_BASE_URL')

        kwargs = {
            'api_key': api_key,
            'model_name': model_name,
            'temperature': 0.7,
        }
        if api_base:
            kwargs['base_url'] = api_base

        return ChatOpenAI(**kwargs)
    
    def _init_google(self, model_name='gemini-pro'):
        """
        初始化Google模型
        """
        if not ChatGooglePalm:
            raise ValueError('Google model not available')
        
        api_key = os.getenv('GOOGLE_API_KEY')
        if not api_key:
            raise ValueError('Google API key not found in environment variables')
        
        return ChatGooglePalm(
            google_api_key=api_key,
            model_name=model_name,
            temperature=0.7
        )
    
    def get_llm(self, provider='openai', model_name=None):
        """
        获取LLM实例
        
        Args:
            provider: 模型提供商 (openai/google)
            model_name: 模型名称
            
        Returns:
            llm: LLM实例
        """
        # 生成缓存键
        cache_key = f"{provider}_{model_name or 'default'}"
        
        # 检查缓存
        if cache_key in self.llm_instances:
            return self.llm_instances[cache_key]
        
        # 初始化模型
        if provider not in self.models:
            raise ValueError(f"Unsupported LLM provider: {provider}")
        
        try:
            llm = self.models[provider](model_name) if model_name else self.models[provider]()
            self.llm_instances[cache_key] = llm
            return llm
        except Exception as e:
            raise RuntimeError(f"Failed to initialize LLM: {str(e)}")
    
    def get_available_models(self):
        """
        获取可用的模型列表
        
        Returns:
            models: 可用模型列表
        """
        available_models = {
            'openai': ['mimo-v2.6-pro', 'mimo-v2.6-flash']
        }
        
        if ChatGooglePalm:
            available_models['google'] = ['gemini-pro', 'gemini-ultra']

        return available_models

# 创建全局LLM管理器实例
llm_manager = LLMManager()
