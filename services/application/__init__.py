"""唯一 HTTP 應用入口。

此套件只組裝已存在的領域服務；它不保存業務狀態，也不把 HTTP 請求中宣稱的
tenant、角色或模型參數當成授權依據。
"""

from .http import Application, AuthenticatedContext, SessionResolver

__all__ = ["Application", "AuthenticatedContext", "SessionResolver"]
