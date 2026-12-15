#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ModelMeta 元数据同步入口。

实际同步逻辑在 `service/model_meta_sync.py`（定时任务直接调用那个），
这里保留脚本入口，便于手工执行：

    python init/init_model_meta.py
"""

import os
import sys

# 添加项目根目录到Python路径
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from service.model_meta_sync import print_meta_summary, sync_model_meta


def init_model_meta_data():
    """执行一次模型元数据同步，返回统计字典（兼容旧调用点）。"""
    return sync_model_meta(reason="init_script")


if __name__ == "__main__":
    print("ModelMeta 数据同步")
    print("=" * 50)
    stats = init_model_meta_data()
    print(f"数据源: {stats.get('source')}")
    print(
        f"新增 {stats.get('created')} 个，更新 {stats.get('updated')} 个，"
        f"跳过 {stats.get('skipped')} 个（上游共 {stats.get('total')} 个）"
    )
    print_meta_summary()
