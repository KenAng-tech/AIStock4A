"""业务域 API 路由包（从 main.py 按域拆出）。

约定（与 auth_api / config_api / scheduler.api 一致）：每个模块导出一个
`router = APIRouter(prefix="/api", tags=[...])`，由 main.py 统一 include_router。
包内模块一律**不得在导入期 import main**：main 在文件末尾才挂 router，
反过来 import 会构成循环导入；共享的常量与工具放在 api/_common.py。
"""