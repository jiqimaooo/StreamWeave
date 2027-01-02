/**
 * 系统日志与实时事件的中文友好化映射：
 * 外层列表优先展示易懂的中文标题、模块与事件名称；点开详情时仍完整保留原始英文消息与字段。
 */

export const logLevelLabels: Record<string, string> = {
  info: "信息",
  warning: "警告",
  error: "错误",
};

export const logModuleLabels: Record<string, string> = {
  playback: "播放服务",
  worker: "后台任务",
  tasks: "任务调度",
  settings: "系统设置",
  auth: "账号安全",
  search_sources: "搜索来源",
  maintenance: "数据维护",
  system: "系统服务",
  emby: "Emby 媒体库",
  catalog: "片库管理",
  quark: "夸克网盘",
  transfer: "转存服务",
};

export const logTaskLabels: Record<string, string> = {
  tmdb_sync: "影视更新与补库",
  resource_availability: "全库维护",
  quark_cache_cleanup: "夸克缓存清理",
  quality_upgrade: "画质自动洗版",
  catalog_supplement: "资源补库",
  catalog_metadata: "元数据校验",
  catalog_cleanup: "孤儿清理",
  search_index_prefetch: "索引预抓取",
  resource_match_audit: "历史资源匹配审计",
};

export const logEventTypeLabels: Record<string, string> = {
  "playback.failed": "播放失败",
  "playback.ready": "播放就绪",
  "playback.repair_queued": "已安排播放修复",
  "playback.current_repaired": "当前播放入口已修复",
  "task.success": "任务完成",
  "task.partial": "任务部分完成",
  "task.failed": "任务运行失败",
  "task.interrupted": "任务被中断",
  "task.skipped": "任务已跳过",
  "task.triggered": "已触发任务",
  "task.run": "手动启动任务",
  "task.stop": "请求停止任务",
  "task.pause": "暂停任务",
  "task.resume": "恢复任务",
  "task.schedule.updated": "任务排期已更新",
  "task.quality_upgrade.config.updated": "画质洗版配置已更新",
  "task.cache_cleanup.config.updated": "缓存清理配置已更新",
  "task.cache_cleanup.confirmed": "已确认执行缓存清理",
  "settings.updated": "系统配置已更新",
  "auth.password_changed": "管理员修改密码",
  "quark.qr_login_succeeded": "夸克扫码登录成功",
  "emby.refresh": "触发 Emby 刷新",
  "search_sources.provider_updated": "切换搜索提供方",
  "search_sources.pansou_synced": "同步盘搜频道",
  "search_sources.custom_imported": "导入自定义频道",
  "search_sources.curated_imported": "导入精选夸克频道",
  "search_sources.noise_cleaned": "清理噪声频道",
  "search_sources.cleanup_muted": "一键清理并屏蔽频道",
  "search_sources.channels_muted": "屏蔽搜索频道",
  "search_sources.channels_unmuted": "恢复屏蔽频道",
  "search_sources.channels_batch_updated": "批量更新频道状态",
  "search_sources.channel_updated": "更新搜索频道",
  "transfer.space_reclaimed": "空间不足自动应急释放缓存",
  "resource_match_audit.scan_requested": "启动历史错配扫描",
  "resource_match_audit.repair_requested": "提交错配修复队列",
};

export function formatLogLevel(level: string): string {
  return logLevelLabels[level.toLowerCase()] || level;
}

export function formatLogModule(module: string): string {
  return logModuleLabels[module] || module;
}

export function formatLogTask(taskKey?: string | null): string | null {
  if (!taskKey) return null;
  return logTaskLabels[taskKey] || taskKey;
}

export function formatLogEventType(eventType: string): string {
  return logEventTypeLabels[eventType] || eventType;
}

/**
 * 将原始英文报错/日志消息转为易懂的中文外层标题，同时返回是否进行了翻译（用于在详情中决定是否附带英文原文）。
 */
export function localizeLogMessage(row: {
  module: string;
  event_type: string;
  message: string;
}): { title: string; translated: boolean; hint?: string } {
  const raw = (row.message || "").trim();
  if (!raw) {
    return { title: formatLogEventType(row.event_type), translated: true };
  }

  const lower = raw.toLowerCase();
  const isPlayback = row.module === "playback" || row.event_type.startsWith("playback.");
  const prefix = isPlayback ? "播放失败：" : "";

  if (lower === "no_available_source" || lower.includes("no_available_source")) {
    return {
      title: `${prefix}当前没有可用片源`,
      translated: true,
      hint: "该影片/分集已无有效的夸克分享源，系统会自动尝试补源，也可在影视中心手动换源。",
    };
  }

  if (lower.startsWith("invalid_media_header")) {
    const extra = raw.split(":").slice(1).join(":").trim();
    return {
      title: `${prefix}视频文件头校验异常${extra ? `（${extra}）` : ""}`,
      translated: true,
      hint: "网盘里的文件可能不是有效视频或已损坏，建议排查或更换片源。",
    };
  }

  const http403 = /client error ['"]?403\b|http\s*403\b/i.test(raw);
  if (http403) {
    if (lower.includes("quark.cn") && lower.includes("/share/")) {
      return {
        title: `${prefix}夸克分享接口触发风控限流（HTTP 403）`,
        translated: true,
        hint: "短时间内请求夸克分享接口过频触发临时风控，等待冷却后会自动恢复。",
      };
    }
    if (lower.includes("quark.cn")) {
      return {
        title: `${prefix}夸克接口拒绝访问（HTTP 403）`,
        translated: true,
        hint: "可能触发风控限流或登录态受限，请稍后重试或检查夸克登录状态。",
      };
    }
    return {
      title: `${prefix}上游接口拒绝访问（HTTP 403）`,
      translated: true,
    };
  }

  const http404 = /client error ['"]?404\b|http\s*404\b/i.test(raw);
  if (http404) {
    if (lower.includes("quark.cn") && lower.includes("/share/")) {
      return {
        title: `${prefix}夸克分享链接已失效或被删除（HTTP 404）`,
        translated: true,
        hint: "原始分享已不存在，系统会自动尝试切换到其他片源或安排补源。",
      };
    }
    if (lower.includes("themoviedb.org")) {
      return {
        title: "TMDB 未找到对应条目或分集资料（HTTP 404）",
        translated: true,
      };
    }
    return {
      title: `${prefix}目标资源不存在（HTTP 404）`,
      translated: true,
    };
  }

  if (/client error ['"]?401\b|http\s*401\b|unauthorized|not authenticated/i.test(raw)) {
    if (lower.includes("quark")) {
      return {
        title: "夸克登录凭据已失效（HTTP 401）",
        translated: true,
        hint: "请前往「系统设置 → 夸克网盘」重新扫码登录更新 Cookie。",
      };
    }
    return {
      title: "上游服务鉴权失败（HTTP 401）",
      translated: true,
    };
  }

  if (/client error ['"]?429\b|http\s*429\b|too many requests/i.test(raw)) {
    return {
      title: `${prefix}上游接口请求过频限流（HTTP 429）`,
      translated: true,
      hint: "触发频率限制，系统将自动退避冷却后重试。",
    };
  }

  const serverErr = raw.match(/server error ['"]?(5\d{2})\b|http\s*(5\d{2})\b/i);
  if (serverErr) {
    const code = serverErr[1] || serverErr[2];
    return {
      title: `${prefix}上游服务器暂时异常（HTTP ${code}）`,
      translated: true,
      hint: "属于外部服务临时故障，通常稍后自动恢复。",
    };
  }

  if (/readtimeout|connecttimeout|timeoutexception|timed out|timeout/i.test(raw) && !/[\u4e00-\u9fa5]/.test(raw)) {
    return {
      title: `${prefix}上游网络连接或响应超时`,
      translated: true,
      hint: "请求上游服务超时，请检查服务器网络或代理状态。",
    };
  }

  if (/connecterror|networkerror|connection refused|name or service not known/i.test(raw) && !/[\u4e00-\u9fa5]/.test(raw)) {
    return {
      title: `${prefix}无法连接到上游服务`,
      translated: true,
      hint: "网络连接中断或目标地址不可达。",
    };
  }

  if (lower.includes("resource lease was lost")) {
    return {
      title: "后台任务租约续期失败，任务已中断",
      translated: true,
      hint: "通常是任务执行耗时过长、Worker 重启或 Redis/数据库连接短暂抖动导致。",
    };
  }

  if (lower.includes("worker restarted before the task completed")) {
    return {
      title: "Worker 重启前任务尚未完成",
      translated: true,
    };
  }

  if (lower.includes("tmdb metadata unavailable")) {
    return {
      title: "TMDB 暂无该影片或分集的元数据",
      translated: true,
    };
  }

  if (lower.includes("quark request failed")) {
    return {
      title: `${prefix}夸克网盘接口返回异常`,
      translated: true,
    };
  }

  // 如果原消息本身包含中文，直接使用第一行作为简洁标题（避免把多行异常栈全塞进外层）
  const firstLine = raw.split(/\r?\n/)[0].trim();
  if (/[\u4e00-\u9fa5]/.test(firstLine)) {
    return { title: firstLine, translated: firstLine !== raw };
  }

  // 其他纯英文报错：补充事件类型中文前缀，让人一眼看出是哪个环节出了错
  const eventLabel = formatLogEventType(row.event_type);
  if (eventLabel !== row.event_type) {
    return {
      title: `${eventLabel}：${firstLine}`,
      translated: true,
    };
  }

  return { title: firstLine, translated: false };
}
