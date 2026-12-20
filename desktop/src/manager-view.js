;(function installManagerView(root, factory) {
  const api = factory()
  if (typeof module === 'object' && module.exports) module.exports = api
  else root.TripPlannerManagerView = api
})(globalThis, () => {
const PHASE_COPY = {
  idle: ['尚未启动', '等待桌面服务启动。'],
  inspecting: ['正在检查配置', '正在确认外置配置与资料位置。'],
  starting: ['正在启动服务', '后端启动完成并通过健康检查后，工作台才会开放。'],
  ready: ['服务已就绪', '电脑上的规划服务正在运行。'],
  stopping: ['正在停止服务', '正在等待本程序启动的后端完成优雅退出。'],
  stopped: ['服务已停止', '本程序启动的后端已退出。'],
  error: ['服务暂不可用', '请根据下方提示检查运行环境或端口配置。'],
}

const ERROR_COPY = {
  address_in_use: '配置端口已被其他程序占用；本程序没有接管或结束该服务。',
  config_missing: '未找到指定的配置文件。',
  config_invalid: '当前配置无法启动服务。',
  config_path_mismatch: '读取到的配置位置与本次启动请求不一致。',
  config_not_found: '未找到外置配置文件；请检查 userData/config/desktop.env 或指定配置文件。',
  profile_incomplete: '已有本机资料缺少配置或数据库；不会自动创建空资料库，请恢复原配置和备份。',
  setup_incomplete: '首次初始化尚未完成；请在本窗口接续同一次初始化或恢复备份。',
  invalid_config: '外置配置缺失必要项或无法通过安全检查。',
  packaged_root_required: '程序运行目录无效，无法确认外置资料边界。',
  packaged_root_invalid: '程序运行目录不完整或已被移动，请重新解压完整程序目录。',
  config_inside_resources: '配置文件必须放在程序目录之外，升级程序时不会保留安装目录内文件。',
  app_data_dir_not_explicit: '配置必须明确指定现有资料目录 APP_DATA_DIR。',
  app_data_dir_must_be_absolute: 'APP_DATA_DIR 必须是绝对路径。',
  app_data_dir_missing: '指定的资料目录不存在；程序不会自动新建空资料库。',
  data_dir_inside_resources: 'SQLite 与图片资料目录必须位于程序目录之外。',
  database_missing: '资料目录中未找到现有 trip_planner.sqlite3；程序不会新建空资料库。',
  database_outside_data_dir: '数据库实际路径不在指定资料目录内，已拒绝启动。',
  database_inside_resources: '数据库必须位于程序目录之外。',
  frontend_dist_mismatch: '随包工作台资源与启动请求不匹配。',
  frontend_dist_missing: '随包工作台资源缺失或不完整，请重新解压完整程序目录。',
  packaged_runtime_missing: '随包后端运行文件缺失，请重新解压完整程序目录。',
  packaged_runtime_invalid: '随包后端运行文件位置无效。',
  packaged_frontend_missing: '随包工作台页面缺失或不完整。',
  packaged_frontend_invalid: '随包工作台页面位置无效。',
  packaged_inspection_invalid: '无法安全检查打包版配置与资料位置。',
  data_directory_invalid: 'APP_DATA_DIR 必须是绝对路径。',
  data_directory_missing: '指定的资料目录不存在。',
  database_inside_installation: '数据库必须位于程序目录之外。',
  frontend_path_mismatch: '随包工作台资源与启动请求不匹配。',
  frontend_path_invalid: '随包工作台资源路径无效。',
  user_data_path_invalid: '应用用户资料路径无效。',
  config_path_invalid: '配置文件路径必须是绝对路径。',
  invalid_inspect_error: '配置检查未能安全完成。',
  packaged_profile_invalid: '打包版启动参数无效。',
  packaged_root_missing: '程序运行目录不存在或不可访问。',
  packaged_resources_missing: '随包运行资源缺失或不完整。',
  packaged_path_invalid: '打包版配置或资料路径未通过安全检查。',
  inspect_failed: '无法安全检查外置配置与资料；请核对配置或完整程序目录。',
  inspect_timeout: '配置检查超时。',
  python_executable_missing: '找不到源码虚拟环境对应的 Python 解释器。',
  backend_entry_missing: '找不到桌面后端入口文件。',
  venv_site_packages_missing: '找不到源码虚拟环境依赖目录。',
  startup_timeout: '后端未能在规定时间内就绪；正在等待它安全退出。',
  health_unreachable: '服务进程未能通过本机健康检查。',
  health_not_healthy: '服务进程尚未报告健康就绪。',
  backend_owned_process_alive: '上一个本程序服务仍在退出，暂不启动第二个实例。',
  stop_still_waiting: '服务仍在优雅停止；本程序不会强制结束它。',
  stop_unconfirmed: '进程已退出，但未收到可信的停止确认。',
  backend_stop_failed: '服务未能确认正常停止。',
}

const CONFIGURATION_STATE_COPY = {
  fresh: '这是新的本机资料位置。只有你明确创建后，程序才会建立独立资料库与电脑身份。',
  setup_incomplete: '首次初始化曾中断；可以接续同一次操作，不会覆盖已有资料。',
  profile_incomplete: '发现已有配置或资料不完整。程序不会把它当新用户，也不会重建空资料库。',
  existing_incomplete: '发现已有资料目录，但没有可安全接续的配置。请恢复备份，不要在此创建新资料库。',
  setup_unavailable: '当前使用显式指定的配置位置；首次初始化只能使用受控的本机默认位置。',
  ready: '本机外置配置已读取。保存只影响下次启动；本页不会连接或测试远端 API。',
}

const CONFIGURATION_FIELD_COPY = {
  llm_base_url: '规划服务地址',
  llm_model_id: '规划模型名称',
  llm_api_key: '规划 API Key',
  llm_effective_api_key: '当前有效规划 API Key',
  extraction_base_url: '结构化抽取服务地址',
  extraction_model_id: '结构化抽取模型名称',
  extraction_api_key: '结构化抽取 API Key',
  ocr_base_url: 'OCR 服务地址',
  ocr_model_id: 'OCR 主模型名称',
  ocr_fallback_model_id: 'OCR 备用模型名称',
  ocr_api_key: 'OCR API Key',
  amap_api_key: '高德服务端 Key',
  amap_web_js_key: '高德网页 JS Key',
  amap_security_js_code: '高德网页安全码',
  app_access_password: '电脑连接密码',
  port: '服务端口',
  legacy_openai_base_url: '旧 OpenAI 服务地址',
}

const CONFIGURATION_ERROR_COPY = {
  invalid_request: '设置请求格式无效；当前配置未更改。',
  invalid_json: '设置请求无法安全读取；当前配置未更改。',
  invalid_utf8: '设置请求编码无效；当前配置未更改。',
  request_too_large: '设置内容超过安全上限；当前配置未更改。',
  unknown_field: '包含不允许修改的配置项；当前配置未更改。',
  invalid_field: '有字段值无效或过长；当前配置未更改。',
  invalid_url: '服务地址必须是无凭据、无查询参数的 HTTP(S) 地址；当前配置未更改。',
  invalid_config: '当前设置与已启用功能的依赖不匹配；当前配置未更改。',
  required_credential: '此字段是当前功能所需的凭据；当前配置未更改。',
  incomplete_credential_group: '该服务需要同时填写地址、模型和密钥；当前配置未更改。',
  revision_conflict: '配置已被其它操作修改。请重新读取后再保存。',
  protected_setting_changed: '设置修改会影响受保护的资料或启动路径；当前配置未更改。',
  config_not_found: '当前配置文件缺失；若存在旧资料，程序不会新建空资料库。',
  config_path_invalid: '配置位置无效；未读取或写入其它位置。',
  user_data_path_invalid: '应用本机资料位置无效；首次初始化已停止。',
  frontend_path_invalid: '当前工作台资源位置无效；首次初始化已停止。',
  packaged_root_invalid: '程序资源目录无法确认；请检查完整的程序目录。',
  config_invalid: '当前配置无法安全读取；原文件保持不变。',
  config_duplicate_key: '配置中存在重复字段；为避免改错值，未保存。',
  config_multiline_value: '配置中存在不受支持的多行字段；未保存。',
  config_too_large: '配置文件超过安全读取上限；未保存。',
  unsafe_path: '配置或资料路径经过符号链接/重解析点，已拒绝访问。',
  configuration_busy: '另一个本机配置操作仍在处理；请稍后重试。',
  file_read_failed: '无法安全读取当前配置；原文件未更改。',
  profile_marker_invalid: '本机初始化记录损坏；资料未更改，请恢复备份。',
  profile_target_mismatch: '当前启动路径与已知本机资料不匹配；未创建或覆盖资料。',
  profile_exists: '此位置已有配置、资料或已知用户记录；不能作为新用户初始化。',
  setup_not_allowed: '当前显式配置不是受控首次初始化位置；未创建资料。',
  setup_incomplete: '本次初始化状态不完整；现有文件均已保留，可按提示接续或恢复。',
  setup_id_mismatch: '初始化接续标识不匹配；未更改资料。',
  setup_target_conflict: '初始化目标已被其它内容占用；未覆盖现有文件。',
  setup_publish_failed: '资料已保留在可恢复状态；请继续同一次初始化。',
  database_initialize_failed: '无法安全初始化新的独立资料库；已有资料未更改。',
  database_missing: '新资料库未完整生成；资料被保留，未启动服务。',
  database_validation_failed: '新资料库完整性校验未通过；文件已保留，未启动服务。',
  reuse_text_service_unavailable: '当前没有完整有效的规划文本服务，无法复用给结构化抽取。',
  write_failed: '保存失败；原配置保持不变。',
  control_unavailable: '当前运行环境无法安全执行本机配置操作。',
  control_spawn_failed: '无法启动本机配置控制进程；未调用任何服务。',
  control_process_failed: '本机配置控制进程未正常完成；未读取原始进程输出。',
  control_input_failed: '无法安全提交设置；请重试。',
  control_timeout: '本机配置操作超时；请检查初始化状态后再重试。',
  control_output_invalid: '本机配置控制结果格式无效；未显示原始输出。',
  control_output_too_large: '本机配置控制结果超过安全上限；未显示原始输出。',
  control_failed: '本机配置操作失败；原始进程输出已隐藏。',
  internal_error: '本机配置操作失败；原配置未主动覆盖。',
}

function formatManagerStatus(status) {
  const phase = status && PHASE_COPY[status.phase] ? status.phase : 'idle'
  const [title, defaultMessage] = PHASE_COPY[phase]
  const configuredError = status && ERROR_COPY[status.errorCode]
  const endpoint = status && status.phase === 'ready' && typeof status.origin === 'string'
    ? status.origin
    : '尚未就绪'
  const listenAddress = status && status.host && status.port
    ? `${status.host}:${status.port}`
    : '等待后端就绪'
  return Object.freeze({
    phase,
    title,
    message: configuredError || defaultMessage,
    listenAddress,
    endpoint,
    canOpenWorkspace: phase === 'ready' && Boolean(status.origin),
    canExit: phase !== 'stopping' || status.errorCode === 'stop_still_waiting',
  })
}

function formatConfigurationState(state) {
  return CONFIGURATION_STATE_COPY[state] || '无法确认本机资料状态；为保护数据，首次初始化已禁用。'
}

function formatConfigurationError(result) {
  if (!result || typeof result !== 'object') return '本机配置操作失败；原始进程输出已隐藏。'
  const message = CONFIGURATION_ERROR_COPY[result.code] || '本机配置操作失败；原始进程输出已隐藏。'
  const fieldLabel = CONFIGURATION_FIELD_COPY[result.field]
  return fieldLabel && ['invalid_field', 'required_credential', 'incomplete_credential_group'].includes(result.code)
    ? `${fieldLabel}：${message}`
    : message
}

function formatEffectiveSource(configuration) {
  const source = configuration && configuration.effective_sources
  if (!source || typeof source !== 'object') return '尚无有效凭据来源。'
  const values = configuration.values || {}
  const labels = { llm: '当前 LLM 配置', openai: '旧 OPENAI_* 兼容配置', missing: '未配置' }
  const apiKey = labels[source.api_key] || '未知来源'
  const baseUrl = labels[source.base_url] || '未知来源'
  const modelId = labels[source.model_id] || '未知来源'
  const effectiveDetails = `有效地址：${values.effective_llm_base_url || '未配置'}；有效模型：${values.effective_llm_model_id || '未配置'}。`
  if (source.api_key === 'openai') {
    return `有效来源：密钥 ${apiKey}，地址 ${baseUrl}，模型 ${modelId}。${effectiveDetails}清除 LLM_API_KEY 不会停用旧兼容密钥。`
  }
  return `有效来源：密钥 ${apiKey}，地址 ${baseUrl}，模型 ${modelId}。${effectiveDetails}旧 OPENAI_* 字段只读保留。`
}

return {
  formatManagerStatus,
  formatConfigurationState,
  formatConfigurationError,
  formatEffectiveSource,
  PHASE_COPY,
  ERROR_COPY,
  CONFIGURATION_STATE_COPY,
  CONFIGURATION_ERROR_COPY,
}
})
