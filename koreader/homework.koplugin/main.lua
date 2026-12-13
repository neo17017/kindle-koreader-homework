--[[
作业屏 —— KOReader 插件

设计要点：
  * 不碰 framebuffer、不用 eips，全部走 KOReader 自己的绘制和触摸，
    这样就不会和 Kindle 原生界面抢屏幕。
  * 数据从极空间（或任意一台常开机器）上的小服务取，一行一条纯文本：
        D|标题|已完成数|总数
        I|序号|正文|是否完成(0/1)|是否重点(0/1)
        N|备注
    不做 JSON 解析，出错面小。
  * 点条目 = 勾选；底部三个按钮：刷新 / 管理 / 看书。
  * 「管理」= 月历选日期 + 整理清单（删除/上移/下移/标重点）+ 字号设置，一个面板三件事。
    整理模式只靠点击，不需要打字（Kindle 没有中文输入法，新增条目仍在手机上录）。
  * 排版：自己折行（不用 TextBoxWidget），这样才能给每一行画删除线；
    行高按屏幕剩余高度均分，不留大片空白。
  * 出错一律写 /mnt/us/homework-plugin.log，插上 USB 就能看。
]]

local Blitbuffer = require("ffi/blitbuffer")
local Device = require("device")
local Font = require("ui/font")
local Geom = require("ui/geometry")
local GestureRange = require("ui/gesturerange")
local InputContainer = require("ui/widget/container/inputcontainer")
local InfoMessage = require("ui/widget/infomessage")
local TextWidget = require("ui/widget/textwidget")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local MenuSorter = require("ui/menusorter")
local util = require("util")
local _ = require("gettext")

local Screen = Device.screen

local LOG = "/mnt/us/homework-plugin.log"
local CONF = "/mnt/us/homework.conf"
local DEFAULT_SERVER = "http://YOUR_NAS_IP:8000"
local DAY_START, DAY_END = 16, 22     -- 这个时段打开时自动显示作业页
local RESUME_MIN_GAP = 15 * 60        -- 休眠超过这么久，再打开就直接显示作业页

-- Kindle 屏是 300dpi，Font:getFace 会按 DPI 放大字号，
-- 所以这里统一用"点"（KOReader 单位），实际像素 = 点 × SCALE。
local SCALE = Screen:scaleBySize(100) / 100

local CJK = "NotoSansCJKsc-Regular"   -- 必须用它，cfont 指向的 NotoSans 没有汉字

local M = { active = nil, suspend_at = nil }

---------------------------------------------------------------- 日志与配置

local function log(msg)
    local f = io.open(LOG, "a")
    if f then
        f:write(os.date("%m-%d %H:%M:%S") .. "  " .. tostring(msg) .. "\n")
        f:close()
    end
end

-- 读 homework.conf，形如：
--     server = http://YOUR_NAS_IP:8000
--     sleep_box = off
-- 一行一个 key = value，# 开头是注释。
local function read_conf()
    local conf = {}
    local f = io.open(CONF, "r")
    if f then
        for line in f:lines() do
            local k, v = line:match("^%s*([%w_]+)%s*=%s*([^#]*)$")
            if k and v then
                v = v:gsub("%s+$", "")
                if v ~= "" then conf[k] = v end
            end
        end
        f:close()
    end
    return conf
end

-- 把配置写回 homework.conf。插件「设置」里改完立刻落盘，
-- 下次开机、重装插件都还在（install_plugin.py 也不会覆盖已有的字体/字号）。
local function write_conf(conf)
    local order = { "server", "sleep_box", "sleep_box_position", "font_max", "font_face" }
    local out, done = {}, {}
    out[#out + 1] = "-- 作业看板配置：插件里点「设置」改的就是这里，也可以手动编辑"
    for _, k in ipairs(order) do
        local v = conf[k]
        if v ~= nil and tostring(v) ~= "" then
            out[#out + 1] = k .. " = " .. tostring(v)
            done[k] = true
        end
    end
    for k, v in pairs(conf) do
        if not done[k] and tostring(v) ~= "" then
            out[#out + 1] = k .. " = " .. tostring(v)
        end
    end
    local ok, err = pcall(function()
        local f = assert(io.open(CONF, "w"))
        f:write(table.concat(out, "\n") .. "\n")
        f:close()
    end)
    if not ok then
        log("配置写入失败：" .. tostring(err))
        return false
    end
    log("配置已保存：font_max=" .. tostring(conf.font_max) .. " font_face=" .. tostring(conf.font_face))
    return true
end

---------------------------------------------------------------- 休眠屏

-- Kindle 休眠时，KOReader 默认在屏幕正中画一个「休眠中」的方框，
-- 正好压在作业内容上。三种处理方式（homework.conf 里 sleep_box 指定）：
--   off    不留任何东西，屏幕就停在作业页          —— 默认，最干净
--   bottom 保留提示，但改成贴着屏幕最下方的一条横幅
--   keep   完全不动你原来的设置
local function get_settings()
    if G_reader_settings then return G_reader_settings end
    local ok, s = pcall(function()
        local DataStorage = require("datastorage")
        local LuaSettings = require("luasettings")
        return LuaSettings:open(DataStorage:getSettingsDir() .. "/settings.reader.lua")
    end)
    if ok then return s end
    return nil
end

local function apply_sleep_screen(mode, pos)
    pcall(function()
        if mode == "keep" then
            log("休眠屏：保持原设置不动")
            return
        end
        local s = get_settings()
        if not s then
            log("休眠屏：拿不到 KOReader 设置，跳过")
            return
        end
        local old = s:readSetting("screensaver_type")
        if mode == "bottom" then
            s:saveSetting("screensaver_type", "message")
            s:saveSetting("screensaver_message_container", "banner")   -- 通栏细条，不是方框
            s:saveSetting("screensaver_message_vertical_position", pos)
            s:saveSetting("screensaver_message_alpha", 100)
            s:saveSetting("screensaver_msg_background", "none")        -- 不铺底色，字直接落在留白带上
        else
            -- disable = 屏幕保持原样，不画任何遮罩
            s:saveSetting("screensaver_type", "disable")
        end
        s:flush()
        log("休眠屏：sleep_box=" .. tostring(mode) .. " position=" .. tostring(pos)
            .. "（原 screensaver_type=" .. tostring(old) .. "）")
    end)
end

---------------------------------------------------------------- 网络

-- 查一下 KOReader 自己的网络状态：true=在线，false=离线，nil=判断不了。
-- 用它是为了把"WiFi 没连"和"服务没启动"这两种完全不同的故障分开，
-- 否则两者都只显示一句"连不上服务器"，家长根本不知道该动哪儿。
local function network_online()
    local ok, network = pcall(require, "ui/network/manager")
    if not ok or not network then return nil end
    local method = network.isOnline or network.isConnected
    if type(method) ~= "function" then return nil end
    local ok2, v = pcall(method, network)
    if ok2 then return v and true or false end
    return nil
end

-- 把 LuaSocket 的英文错误翻成"照着做就能好"的中文。
local function explain(err)
    local e = tostring(err or ""):lower()
    if e:find("timeout") then
        return "请求超时（WiFi 信号弱，或电脑上的看板没开）"
    elseif e:find("refused") then
        return "服务器拒绝连接（看板程序没启动）"
    elseif e:find("unreachable") or e:find("no route") then
        return "网络不通（Kindle 没连上 WiFi）"
    elseif e:find("not known") or e:find("resolve") then
        return "服务器地址解析不了（IP 变了？）"
    elseif e == "" then
        return "没有任何响应"
    end
    return tostring(err)
end

local function http_get(url)
    local ok, http = pcall(require, "socket.http")
    if not ok or not http then return nil, "socket.http 不可用" end
    local ok2, ltn12 = pcall(require, "ltn12")
    if not ok2 or not ltn12 then return nil, "ltn12 不可用" end

    -- 5 秒：局域网正常几十毫秒就回来了；Kindle 刚从休眠醒来时 WiFi 要重连，
    -- 3 秒太短会把"慢"误判成"连不上"。
    http.TIMEOUT = 5
    local chunks = {}
    -- 注意：第一个 nil 之后还有真正的错误原因，之前只接一个值就把它丢了，
    -- 界面上于是永远只有一句笼统的"连不上服务器"。
    local ok3, code, err1 = pcall(http.request, {
        url = url,
        sink = ltn12.sink.table(chunks),
        method = "GET",
    })
    if not ok3 then
        return nil, "请求出错：" .. tostring(code)
    end
    if not code then
        return nil, explain(err1)
    end
    local body = table.concat(chunks)
    if body == "" then
        return nil, "服务器返回空内容 HTTP " .. tostring(code)
    end
    return body
end

-- 把 "D|...", "I|...", "N|..." 解析成结构
local function parse(text)
    local data = { items = {}, notes = {}, label = "", done = 0, total = 0,
                   carried = "" }
    for line in (text or ""):gmatch("[^\n]+") do
        local kind = line:sub(1, 1)
        if kind == "D" then
            local label, done, total = line:match("^D|([^|]*)|([^|]*)|([^|]*)")
            data.label = label or ""
            data.done = tonumber(done) or 0
            data.total = tonumber(total) or 0
        elseif kind == "I" then
            -- 新版服务端在行尾逐次多给了几段，老版没有。从最长的格式往下试，
            -- 服务端和插件谁先更新都不会丢条目。
            -- 第 8、9 段是跨天统计（本周/本月完成次数），没有统计就是空串。
            local idx, txt, dn, hot, subj, sdate, wk, mo =
                line:match("^I|(%d+)|([^|]*)|([^|]*)|([^|]*)|([^|]*)|([^|]*)|([^|]*)|([^|]*)")
            if not idx then
                idx, txt, dn, hot, subj, sdate =
                    line:match("^I|(%d+)|([^|]*)|([^|]*)|([^|]*)|([^|]*)|([^|]*)")
            end
            if not idx then
                idx, txt, dn, hot = line:match("^I|(%d+)|([^|]*)|([^|]*)|([^|]*)")
            end
            if idx then
                table.insert(data.items, {
                    idx = tonumber(idx),
                    text = txt or "",
                    done = dn == "1",
                    hot = hot == "1",
                    subject = subj or "",
                    sdate = sdate or "",
                    wk = tonumber(wk) or 0,
                    mo = tonumber(mo) or 0,
                })
            end
        elseif kind == "N" then
            table.insert(data.notes, line:sub(3))
        elseif kind == "C" then
            data.carried = line:sub(3)      -- 这一屏是从哪天顺延来的
        end
    end
    return data
end

---------------------------------------------------------------- 折行与测宽

-- 返回一个带缓存的测量函数：measure(str) -> 像素宽度
local function make_measurer(face, fs_px)
    local cache = {}
    return function(s)
        local c = cache[s]
        if c == nil then
            local ok, sz = pcall(function()
                return TextWidget:new{ text = s, face = face }:getSize().w
            end)
            c = (ok and sz and sz > 0) and sz or math.floor(fs_px * 0.5)
            cache[s] = c
        end
        return c
    end
end

-- 按像素宽度折行（中英混排，逐字累加）
local function wrap_text(text, max_w, measure)
    local lines, cur, cur_w = {}, {}, 0
    for _, ch in ipairs(util.splitToChars(text)) do
        if ch == "\n" then
            lines[#lines + 1] = table.concat(cur)
            cur, cur_w = {}, 0
        else
            local w = measure(ch)
            if cur_w + w > max_w and #cur > 0 then
                lines[#lines + 1] = table.concat(cur)
                cur, cur_w = { ch }, w
            else
                cur[#cur + 1] = ch
                cur_w = cur_w + w
            end
        end
    end
    if #cur > 0 then lines[#lines + 1] = table.concat(cur) end
    if #lines == 0 then lines[1] = "" end
    return lines
end

---------------------------------------------------------------- 页面

local Page = InputContainer:extend{
    text = nil,
    plugin = nil,
    day = nil,          -- 这一页显示的是哪一天（可翻历史）
    edit = false,       -- 整理模式：点条目不勾选，而是打开「删除/上移/重点」面板
}

function Page:init()
    self:_init()
    self.dimen = Geom:new{ x = 0, y = 0, w = Screen:getWidth(), h = Screen:getHeight() }
    self.ges_events = {
        Tap = { GestureRange:new{ ges = "tap", range = function() return self.dimen end } },
    }
    self.data = parse(self.text)
    self:build()
end

-- 依据条目数量挑字号，并把行高铺满可用高度
function Page:build()
    local W, H = self.dimen.w, self.dimen.h

    -- 每次重画都重新读配置：在「设置」里改完立刻生效，不用重启
    local conf = read_conf()
    self.font_max = tonumber(conf.font_max) or 0        -- 0 = 自动铺满
    self.font_face = conf.font_face or CJK

    local m = math.floor(W * 0.038)
    self.margin = m
    self.header_h = math.floor(H * 0.082)
    self.note_h = math.floor(H * 0.042)
    self.btn_h = math.floor(H * 0.066)
    -- 按钮上方专门留一条空白带：Kindle 休眠时 KOReader 的「休眠中」提示会停在这里，
    -- 既不压住作业条目，也不压住备注和按钮。
    self.sleep_band = math.floor(H * 0.045)

    local btn_bottom = H - math.floor(H * 0.016)
    self.btn_y = btn_bottom - self.btn_h
    local note_top = self.btn_y - self.sleep_band - self.note_h

    local top = self.header_h + math.floor(H * 0.012)
    -- 列表底部要给备注上方那条虚线留出空档，否则最后一条的虚线会贴上去
    local avail = note_top - math.floor(H * 0.024) - top

    local box_max = math.floor(W * 0.058)
    -- 勾选框到正文的间距。原来 0.020W（21px），在 300ppi 上只有 1.8mm，
    -- 勾选框几乎贴着第一个字，看着像两样东西叠在一起。放到 0.030W。
    local gap = math.floor(W * 0.030)
    local text_w = W - m * 2 - box_max - gap - math.floor(W * 0.010)
    self.gap = gap
    self.text_w = text_w
    self.top = top
    self.avail = avail

    self.face_hdr = Font:getFace(self.font_face, 25)
    self.face_ftr = Font:getFace(self.font_face, 18)
    self.face_note = Font:getFace(self.font_face, 15)

    local items = self.data.items

    -- 科目抬头（「语文」「数学」）本身不是作业，不占条目名额，
    -- 但要占屏幕高度。先数出一共有几组，排版时把它们的高度预留出来，
    -- 否则最后一组会被挤到按钮底下去。
    local ngroups = 0
    local prev_subj = nil
    for _, it in ipairs(items) do
        local s = it.subject or ""
        if s ~= "" and s ~= prev_subj then ngroups = ngroups + 1 end
        prev_subj = s
    end
    self.ngroups = ngroups

    if #items == 0 then
        self.rows = {}
        self.empty = true
        self.fs_px = math.floor(46 * SCALE)
        self.box_w = box_max
        self.face_empty = Font:getFace(self.font_face, 30)
        return
    end
    self.empty = false

    local n = #items
    local MAX_ROW = math.floor(H * 0.22)      -- 单行最高，避免 2 条作业被拉成巨行
    local chosen

    -- 先算每条的字数，用于快速跳过明显放不下的字号（避免反复全量折行，PW3 上很慢）
    local nchars = {}
    for i, it in ipairs(items) do
        nchars[i] = #util.splitToChars(it.text)
    end

    -- 条目少的时候允许更大字号，把屏幕填满
    -- font_max 是用户在「设置」里定的字号上限（单位：点）。设了就绝不超，0 表示自动铺满。
    local pts = { 56, 50, 45, 40, 36, 33, 30, 28, 26, 24, 22, 20, 18, 17, 16, 15, 14, 13, 12 }
    local cap = self.font_max
    local cands = {}
    for _, pt in ipairs(pts) do
        if (n <= 4 or pt <= 40) and (cap <= 0 or pt <= cap) then cands[#cands + 1] = pt end
    end
    if #cands == 0 then cands[1] = (cap > 0) and cap or 26 end
    local smallest = cands[#cands]

    -- 从大到小试字号，选第一个"最挤的那行也放得下"的
    for _, pt in ipairs(cands) do
        local fs_px = Screen:scaleBySize(pt)
        local line_h = math.floor(fs_px * 1.30)
        local vpad = math.floor(fs_px * 0.26)
        -- 抬头行的带宽。抬头只有字、不再画下横线（那条粗线把版面切得很碎，
        -- 和条目之间的细分隔线打架），所以比原来收窄一点，靠留白分组。
        local hdr_h = (ngroups > 0) and math.floor(fs_px * 1.70) or 0
        local hdr_total = hdr_h * ngroups

        -- 跨天统计块（右上角两行小字）的宽度：字号随正文缩放，
        -- 「本周 5 次」约 5.6 个小字宽。没有带统计的条目时为 0，不占地方。
        -- 注意 pt 是点、fs_px 是像素，getFace 要的是点，两套都存好别混。
        local stat_pt = math.max(9, math.floor(pt * 0.42))
        local stat_w = 0
        for _, it in ipairs(items) do
            if (it.wk or 0) > 0 or (it.mo or 0) > 0 then
                stat_w = math.max(stat_w, math.floor(Screen:scaleBySize(stat_pt) * 5.6))
            end
        end

        -- 粗估：中英混排平均字宽约 0.62em
        local cpl = math.max(1, math.floor(text_w / (fs_px * 0.62)))
        local stat_chars = math.floor(stat_w / (fs_px * 0.62))
        local est = 0
        for i = 1, n do
            local need = (items[i].wk or 0) > 0 or (items[i].mo or 0) > 0
            est = est + math.ceil((nchars[i] + (need and stat_chars or 0)) / cpl) * line_h + vpad * 2
        end
        if est + hdr_total <= avail * 1.25 or pt == smallest then
            local face = Font:getFace(self.font_face, pt)
            local measure = make_measurer(face, fs_px)
            local box = math.min(box_max, math.max(math.floor(24 * SCALE), math.floor(fs_px * 0.80)))

            local rows, max_min = {}, 0
            for i, it in ipairs(items) do
                -- 有统计的条目正文要从右侧让出一块，折行时就按减完的宽度算
                local has_stat = (it.wk or 0) > 0 or (it.mo or 0) > 0
                local lines = wrap_text(it.text, text_w - (has_stat and stat_w or 0), measure)
                local lws = {}
                for j, s in ipairs(lines) do
                    lws[j] = measure(s)
                end
                local th = #lines * line_h
                local minh = th + vpad * 2
                if minh > max_min then max_min = minh end
                rows[i] = {
                    lines = lines, lws = lws, th = th, line_h = line_h,
                    minh = minh, vpad = vpad,
                    item = it, face = face, fs_px = fs_px, pt = pt,
                }
            end
            -- 每条前面可能有一条抬头，累计出它上方的额外高度。
            -- 注意：必须**先**把自己这条抬头的高度加进 acc，再写 off[i]。
            -- 反过来的话，带抬头的那一行拿到的偏移量不含自己的抬头，
            -- 抬头就会画到上一行的正文里去（上一版的真实故障）。
            local off, acc, cur = {}, 0, nil
            for i, it in ipairs(rows) do
                local s = it.item.subject or ""
                if s ~= "" and s ~= cur then
                    acc = acc + hdr_h
                    it.hdr = s
                    it.sdate = it.item.sdate or ""
                    it.hdr_h = hdr_h
                end
                off[i] = acc
                cur = s
            end
            if max_min * n + acc <= avail or pt == smallest then
                chosen = { rows = rows, max_min = max_min, fs_px = fs_px,
                           box = box, off = off, hdr_total = acc,
                           stat_w = stat_w, stat_pt = stat_pt }
                break
            end
        end
    end

    local rows = chosen.rows
    local off = chosen.off
    local start
    if cap > 0 then
        -- 用户限定了字号：每条高度 = 自己正文需要的高度 + 统一的额外留白。
        -- 上一版是「所有行都取最挤那条的行高」，于是单行的条目上下各空半行、
        -- 折了行的条目刚好占满，第一条和第二条之间就显出一道特别宽的空隙。
        -- 现在每行只拿自己需要的高度，再多加同样多的 pad：
        -- 相邻两条正文之间的空隙恒等于 pad，行间距自然就一致了。
        local sum_min = 0
        for _, r in ipairs(rows) do sum_min = sum_min + r.minh end
        local free = avail - sum_min - chosen.hdr_total
        local pad = 0
        if n > 0 and free > 0 then
            pad = math.floor(free / n)
            -- 留白别无限摊开：最多一个字高，再多就让它整体居中、上下留白
            local pad_cap = math.floor(chosen.fs_px * 1.0)
            if pad > pad_cap then pad = pad_cap end
        end
        local total = sum_min + pad * n + chosen.hdr_total
        start = top + math.min(math.floor((avail - total) / 2), math.floor(H * 0.012))
        local y_cur, prev_off = start, 0
        for i, r in ipairs(rows) do
            y_cur = y_cur + (off[i] - prev_off)
            prev_off = off[i]
            r.h = r.minh + pad
            r.y = y_cur
            y_cur = y_cur + r.h
        end
    else
        -- 行高：均分可用高度（先扣掉抬头占的），但不低于内容需要、不高于 MAX_ROW
        local row_h = math.floor((avail - chosen.hdr_total) / n)
        if row_h > MAX_ROW then row_h = MAX_ROW end
        if row_h < chosen.max_min then row_h = chosen.max_min end

        local total = row_h * n + chosen.hdr_total
        start = top + math.min(math.floor((avail - total) / 2), math.floor(H * 0.012))
        for i, r in ipairs(rows) do
            r.h = row_h
            r.y = start + (i - 1) * row_h + off[i]
        end
    end

    self.rows = rows
    self.fs_px = chosen.fs_px
    self.box_w = chosen.box
    self.stat_w = chosen.stat_w or 0
    self.stat_pt = chosen.stat_pt or 9
end

local function paint_box(bb, x, y, w, h, filled, lw)
    if filled then
        bb:paintRect(x, y, w, h, Blitbuffer.COLOR_BLACK)
        return
    end
    bb:paintRect(x, y, w, lw, Blitbuffer.COLOR_BLACK)
    bb:paintRect(x, y + h - lw, w, lw, Blitbuffer.COLOR_BLACK)
    bb:paintRect(x, y, lw, h, Blitbuffer.COLOR_BLACK)
    bb:paintRect(x + w - lw, y, lw, h, Blitbuffer.COLOR_BLACK)
end

-- 虚线：条目之间、区块之间用它分隔。
-- 实线在 300ppi 的屏上像表格框，把整页切成一格一格；短划线只做"这里换一条了"的
-- 提示，比实线轻得多，也不会和勾选框的边框抢注意力。
local function paint_dashed(bb, x, y, w, thick, dash, gap, color)
    local cx = x
    while cx < x + w do
        local seg = math.min(dash, x + w - cx)
        bb:paintRect(cx, y, seg, thick, color)
        cx = cx + dash + gap
    end
end

---------------------------------------------------------------- 日期工具

local MONTH_DAYS = { 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31 }

local function days_in_month(y, m)
    if m == 2 and ((y % 4 == 0 and y % 100 ~= 0) or y % 400 == 0) then
        return 29
    end
    return MONTH_DAYS[m] or 30
end

-- 0 = 周日。蔡勒公式，不依赖 os.time 的时区/夏令时，免得月初差一天。
local function weekday_of(y, m, d)
    if m < 3 then y = y - 1; m = m + 12 end
    local K, J = y % 100, math.floor(y / 100)
    local h = (d + math.floor(13 * (m + 1) / 5) + K + math.floor(K / 4)
               + math.floor(J / 4) + 5 * J) % 7
    return (h + 6) % 7          -- h: 0=周六 1=周日 2=周一 … 换成 0=周日
end

local function day_str(y, m, d)
    return string.format("%04d-%02d-%02d", y, m, d)
end

local WD_CN = { "日", "一", "二", "三", "四", "五", "六" }

---------------------------------------------------------------- 月历（选日期）
-- 不用 KOReader 自带的 CalendarView：各版本构造参数不一样，翻车了整页会卡住。
-- 自己画一个月历，只依赖 paintRect + TextWidget，跟作业页同一套写法。

local CalPage = InputContainer:extend{
    month = nil,        -- "2026-11"
    plugin = nil,
    has = nil,          -- { ["2026-11-01"] = {done, total} }
    day = nil,          -- 当前正在看的那天，格子上高亮
    today = nil,
}

function CalPage:init()
    self:_init()
    self.dimen = Geom:new{ x = 0, y = 0, w = Screen:getWidth(), h = Screen:getHeight() }
    self.ges_events = {
        Tap = { GestureRange:new{ ges = "tap", range = function() return self.dimen end } },
    }
    self:build()
end

function CalPage:build()
    local W, H = self.dimen.w, self.dimen.h
    local conf = read_conf()
    self.font_face = conf.font_face or CJK
    local m = math.floor(W * 0.038)
    self.margin = m

    self.face_hdr = Font:getFace(self.font_face, 22)
    self.face_mon = Font:getFace(self.font_face, 26)
    self.face_wd  = Font:getFace(self.font_face, 15)
    self.face_day = Font:getFace(self.font_face, 22)
    self.face_sm  = Font:getFace(self.font_face, 12)
    self.face_ftr = Font:getFace(self.font_face, 18)

    self.header_h = math.floor(H * 0.080)
    self.bar_y = self.header_h + math.floor(H * 0.014)
    self.bar_h = math.floor(H * 0.075)
    self.wd_y = self.bar_y + self.bar_h + math.floor(H * 0.010)
    self.wd_h = math.floor(H * 0.042)
    self.btn_h = math.floor(H * 0.066)
    self.btn_y = H - math.floor(H * 0.030) - self.btn_h

    local grid_top = self.wd_y + self.wd_h
    local avail = self.btn_y - math.floor(H * 0.034) - grid_top
    self.cell_w = math.floor((W - m * 2) / 7)
    self.cell_h = math.floor(avail / 6)
    self.grid_x = m + math.floor((W - m * 2 - self.cell_w * 7) / 2)
    self.grid_y = grid_top

    local y, mo = self.month:match("^(%d%d%d%d)%-(%d%d)$")
    self.year, self.mon = tonumber(y) or 2026, tonumber(mo) or 1
    self.first_wd = weekday_of(self.year, self.mon, 1)
    self.ndays = days_in_month(self.year, self.mon)

    -- 月份左右翻页按钮
    self.btn_prev = Geom:new{ x = m, y = self.bar_y, w = math.floor(W * 0.16), h = self.bar_h }
    self.btn_next = Geom:new{ x = W - m - math.floor(W * 0.16), y = self.bar_y,
                              w = math.floor(W * 0.16), h = self.bar_h }
    -- 底部：回今天 / 返回
    local g = math.floor(W * 0.02)
    local bw = math.floor((W - m * 2 - g) / 2)
    self.btn_today = Geom:new{ x = m, y = self.btn_y, w = bw, h = self.btn_h }
    self.btn_back  = Geom:new{ x = m + bw + g, y = self.btn_y, w = bw, h = self.btn_h }
end

function CalPage:paintTo(bb, x, y)
    local W, H = self.dimen.w, self.dimen.h
    local m = self.margin
    bb:paintRect(x, y, W, H, Blitbuffer.COLOR_WHITE)

    local pad = math.floor(self.header_h * 0.26)
    local t = TextWidget:new{ text = _("选择日期"), face = self.face_hdr }
    t:paintTo(bb, x + m, y + pad)
    bb:paintRect(x + m, y + self.header_h - 6, W - m * 2, 5, Blitbuffer.COLOR_BLACK)

    -- 月份 + 左右翻页
    local mon = TextWidget:new{
        text = string.format(_("%d 年 %d 月"), self.year, self.mon),
        face = self.face_mon,
    }
    local msz = mon:getSize()
    mon:paintTo(bb, x + math.floor((W - msz.w) / 2),
                y + self.bar_y + math.floor((self.bar_h - msz.h) / 2))
    for _, side in ipairs({ { "‹", self.btn_prev }, { "›", self.btn_next } }) do
        local b = side[2]
        paint_box(bb, x + b.x, y + b.y, b.w, b.h, false, 3)
        local c = TextWidget:new{ text = side[1], face = self.face_mon }
        local sz = c:getSize()
        c:paintTo(bb, x + b.x + math.floor((b.w - sz.w) / 2),
                  y + b.y + math.floor((b.h - sz.h) / 2))
    end

    -- 星期表头
    for i = 0, 6 do
        local w = TextWidget:new{ text = WD_CN[i + 1], face = self.face_wd }
        local sz = w:getSize()
        w:paintTo(bb, x + self.grid_x + i * self.cell_w + math.floor((self.cell_w - sz.w) / 2),
                  y + self.wd_y + math.floor((self.wd_h - sz.h) / 2))
    end

    -- 日期格：有作业的画实心小点，今天描粗框，正在看的那天反白
    for d = 1, self.ndays do
        local slot = self.first_wd + d - 1
        local col, row = slot % 7, math.floor(slot / 7)
        if row <= 5 then
            local cx = x + self.grid_x + col * self.cell_w
            local cy = y + self.grid_y + row * self.cell_h
            local ds = day_str(self.year, self.mon, d)
            local ins = math.floor(self.cell_w * 0.10)
            local bw2, bh2 = self.cell_w - ins * 2, self.cell_h - ins * 2
            local sel = (ds == (self.day or ""))
            local is_today = (ds == (self.today or ""))
            local info = self.has and self.has[ds]
            if sel then
                bb:paintRect(cx + ins, cy + ins, bw2, bh2, Blitbuffer.COLOR_BLACK)
            elseif is_today then
                paint_box(bb, cx + ins, cy + ins, bw2, bh2, false, 4)
            elseif info then
                paint_box(bb, cx + ins, cy + ins, bw2, bh2, false, 1)
            end
            local num = TextWidget:new{
                text = tostring(d), face = self.face_day,
                fgcolor = sel and Blitbuffer.COLOR_WHITE or Blitbuffer.COLOR_BLACK,
            }
            local nsz = num:getSize()
            local ny = cy + math.floor(bh2 * 0.30) - math.floor(nsz.h / 2) + ins
            num:paintTo(bb, cx + math.floor((self.cell_w - nsz.w) / 2), ny)
            if info then
                local sub = TextWidget:new{
                    text = string.format("%d/%d", info[1], info[2]),
                    face = self.face_sm,
                    fgcolor = sel and Blitbuffer.COLOR_WHITE or Blitbuffer.COLOR_GRAY_9,
                }
                local ssz = sub:getSize()
                sub:paintTo(bb, cx + math.floor((self.cell_w - ssz.w) / 2),
                            cy + math.floor(bh2 * 0.72) - math.floor(ssz.h / 2) + ins)
            end
        end
    end

    -- 底部按钮
    local labels = { { _("回今天"), self.btn_today }, { _("返回"), self.btn_back } }
    for _, pair in ipairs(labels) do
        local b = pair[2]
        paint_box(bb, x + b.x, y + b.y, b.w, b.h, false, 4)
        local w = TextWidget:new{ text = pair[1], face = self.face_ftr }
        local sz = w:getSize()
        w:paintTo(bb, x + b.x + math.floor((b.w - sz.w) / 2),
                  y + b.y + math.floor((b.h - sz.h) / 2))
    end
end

function CalPage:close()
    UIManager:close(self)
    if self.plugin and self.plugin.cal == self then self.plugin.cal = nil end
end

function CalPage:gotoMonth(off)
    local y, mo = self.year, self.mon + off
    while mo < 1 do mo = mo + 12; y = y - 1 end
    while mo > 12 do mo = mo - 12; y = y + 1 end
    local mon = string.format("%04d-%02d", y, mo)
    self:close()
    self.plugin:showCalendar(mon, self.day)
end

function CalPage:pick(ds)
    self:close()
    self.plugin:showPage(ds)
end

function CalPage:onTap(_, ges)
    if not ges or not ges.pos then return true end
    local p = ges.pos
    local now = os.time()
    if self.last_tap and now - self.last_tap < 1 then return true end
    self.last_tap = now

    local function inside(b)
        return b and p.x >= b.x and p.x <= b.x + b.w and p.y >= b.y and p.y <= b.y + b.h
    end

    if inside(self.btn_prev) then self:gotoMonth(-1) return true end
    if inside(self.btn_next) then self:gotoMonth(1) return true end
    if inside(self.btn_today) then self:pick(os.date("%Y-%m-%d")) return true end
    if inside(self.btn_back) then self:close() return true end

    local gx, gy = self.grid_x, self.grid_y
    if p.x >= gx and p.x < gx + self.cell_w * 7
        and p.y >= gy and p.y < gy + self.cell_h * 6 then
        local col = math.floor((p.x - gx) / self.cell_w)
        local row = math.floor((p.y - gy) / self.cell_h)
        local d = row * 7 + col - self.first_wd + 1
        if d >= 1 and d <= self.ndays then
            self:pick(day_str(self.year, self.mon, d))
        end
    end
    return true
end

function Page:paintTo(bb, x, y)
    local W, H = self.dimen.w, self.dimen.h
    local m = self.margin

    bb:paintRect(x, y, W, H, Blitbuffer.COLOR_WHITE)

    -- 顶栏：日期 + 进度
    local pad = math.floor(self.header_h * 0.22)
    local hdr = TextWidget:new{ text = self.data.label ~= "" and self.data.label or _("作业"), face = self.face_hdr }
    hdr:paintTo(bb, x + m, y + pad)
    local prog_txt = self.edit and _("编辑中") or string.format("%d/%d", self.data.done, self.data.total)
    local prog = TextWidget:new{ text = prog_txt, face = self.face_hdr }
    prog:paintTo(bb, x + W - m - prog:getSize().w, y + pad)
    bb:paintRect(x + m, y + self.header_h - 6, W - m * 2, 5, Blitbuffer.COLOR_BLACK)

    if self.empty then
        local t = TextWidget:new{ text = _("今天没有作业"), face = self.face_empty }
        local sz = t:getSize()
        t:paintTo(bb, x + math.floor((W - sz.w) / 2), y + self.top + math.floor(self.avail * 0.30))
    end

    -- 条目
    for _, r in ipairs(self.rows) do
        local row_y = y + r.y
        local it = r.item
        local box_y = row_y + math.floor((r.h - self.box_w) / 2)
        local text_y = row_y + math.floor((r.h - r.th) / 2)
        local tx = x + m + self.box_w + self.gap

        -- 科目抬头：单独一行粗体字 + 底下一条粗线，没有勾选框。
        -- 孩子一眼能分出「这是语文那一栏」和「这是要打勾的一条」。
        if r.hdr then
            local hpt = math.max(9, math.floor((r.pt or 26) * 0.86))
            local hface = Font:getFace(self.font_face, hpt)
            local hw = TextWidget:new{ text = r.hdr, face = hface }
            local hsz = hw:getSize()
            -- 以条目自身为基准往上排：字底离条目上沿 0.20 个字高。
            -- 不再画下横线——一条粗线横在抬头下面，会把版面切成一块一块的，
            -- 还和条目之间的细分隔线撞在一起，看着很割裂。现在只靠留白分组：
            -- 抬头和它下面那条作业贴得近，和上面那一组就自然拉开了。
            local fspx = r.fs_px or Screen:scaleBySize(r.pt or 26)
            local hy = row_y - math.floor(fspx * 0.20) - hsz.h
            hw:paintTo(bb, x + m, hy)
            if r.sdate and r.sdate ~= "" then
                local spt = math.max(8, math.floor((r.pt or 26) * 0.60))
                local sf = Font:getFace(self.font_face, spt)
                local sw = TextWidget:new{
                    text = r.sdate, face = sf, fgcolor = Blitbuffer.COLOR_GRAY_9,
                }
                local ssz = sw:getSize()
                sw:paintTo(bb, x + W - m - ssz.w,
                           hy + math.floor((hsz.h - ssz.h) / 2))
            end
        end

        -- 重点条：原来只按 gap*0.32 算宽度（6px），在 1072 宽的 300ppi 屏上
        -- 几乎看不出来，等于没有标记。改成跟勾选框同量级的粗条，贴左边缘，
        -- 未勾选纯黑、勾选后转灰（保留痕迹，回看时还知道哪条是重点）。
        if it.hot then
            local bar_w = math.floor(self.box_w * 0.48)
            if bar_w > m - 14 then bar_w = m - 14 end
            if bar_w < 8 then bar_w = 8 end
            local bar_x = x + m - bar_w - 12
            if bar_x < x + 2 then bar_x = x + 2 end
            bb:paintRect(bar_x, row_y + math.floor(r.h * 0.14),
                         bar_w, math.floor(r.h * 0.72),
                         it.done and Blitbuffer.COLOR_GRAY_9 or Blitbuffer.COLOR_BLACK)
        end
        paint_box(bb, x + m, box_y, self.box_w, self.box_w, it.done, 4)

        for j, s in ipairs(r.lines) do
            local lw = TextWidget:new{
                text = s,
                face = r.face,
                fgcolor = it.done and Blitbuffer.COLOR_GRAY_9 or Blitbuffer.COLOR_BLACK,
            }
            local ly = text_y + (j - 1) * r.line_h
            lw:paintTo(bb, tx, ly)
            if it.done then
                -- 删除线：按这一行实际宽度画在文字中线上
                local thick = math.max(2, math.floor(r.fs_px / 20))
                local sy = ly + math.floor(r.line_h * 0.52)
                bb:paintRect(tx, sy, math.max(4, r.lws[j] or 0), thick, Blitbuffer.COLOR_BLACK)
            end
        end

        -- 跨天统计：右上角两行灰字。正文折行宽度在 build() 里已经让出过，
        -- 这里只管画，位置按行高垂直居中，右对齐到正文右边界。
        if (it.wk or 0) > 0 or (it.mo or 0) > 0 then
            local sf = Font:getFace(self.font_face, self.stat_pt)
            local lh = math.floor(Screen:scaleBySize(self.stat_pt) * 1.28)
            local stat_lines = {
                string.format("本周 %d 次", it.wk or 0),
                string.format("本月 %d 次", it.mo or 0),
            }
            local sy = row_y + math.floor((r.h - lh * #stat_lines) / 2)
            for _, s in ipairs(stat_lines) do
                local w = TextWidget:new{
                    text = s, face = sf, fgcolor = Blitbuffer.COLOR_GRAY_9,
                }
                w:paintTo(bb, x + W - m - w:getSize().w, sy)
                sy = sy + lh
            end
        end

        -- 条目之间用浅灰虚线分隔，不再是实线（实线像表格框，把整页切碎）
        paint_dashed(bb, x + m, row_y + r.h - 2, W - m * 2, 2,
                     math.max(9, math.floor(r.fs_px * 0.32)),
                     math.max(8, math.floor(r.fs_px * 0.24)),
                     Blitbuffer.COLOR_LIGHT_GRAY)
    end

    -- 备注：顺延提示优先占这一行，让人一眼知道「这不是今天的作业」
    local foot = nil
    if self.data.carried and self.data.carried ~= "" then
        foot = _("还没录今天的 · 顺延自 ") .. self.data.carried
        if #self.data.notes > 0 then
            foot = foot .. "    · " .. table.concat(self.data.notes, "    · ")
        end
    elseif #self.data.notes > 0 then
        foot = "· " .. table.concat(self.data.notes, "    · ")
    end
    local note_y = self.btn_y - self.sleep_band - self.note_h
    if foot then
        -- 备注（提醒事项）单独一块，上面一条虚线，跟作业列表分开
        paint_dashed(bb, x + m, y + note_y - 10, W - m * 2, 2,
                     math.max(12, math.floor(W * 0.020)),
                     math.max(9, math.floor(W * 0.014)),
                     Blitbuffer.COLOR_GRAY_9)
        local note = TextWidget:new{ text = foot, face = self.face_note }
        note:paintTo(bb, x + m, y + note_y + 6)
    end

    -- 底部三个按钮：刷新 / 管理 / 看书
    -- 日期、编辑、设置原来占三个格子，把底栏挤成五份、字小得难认。三件事都是
    -- 家长要动点什么才用得上，收进「管理」一个入口；孩子日常只碰刷新和看书。
    local gap = math.floor(W * 0.022)
    local bw = math.floor((W - m * 2 - gap * 2) / 3)
    local by = y + self.btn_y
    local names = { _("刷新"), self.edit and _("完成") or _("管理"), _("看书") }
    local geoms = {
        Geom:new{ x = m,                  y = self.btn_y, w = bw, h = self.btn_h },
        Geom:new{ x = m + (bw + gap),     y = self.btn_y, w = bw, h = self.btn_h },
        Geom:new{ x = m + (bw + gap) * 2, y = self.btn_y, w = bw, h = self.btn_h },
    }
    self.btn_refresh, self.btn_mgr, self.btn_exit = geoms[1], geoms[2], geoms[3]

    -- 按钮里文字万一偏宽，量一下再决定要不要缩字号（不同中文字体宽度差得不少）
    local face_btn = self.face_ftr
    local widest = 0
    for i = 1, #names do
        local ok, w = pcall(function()
            return TextWidget:new{ text = names[i], face = face_btn }:getSize().w
        end)
        if ok and w and w > widest then widest = w end
    end
    if widest > bw - 12 then
        face_btn = Font:getFace(self.font_face, 14)
    end
    for i = 1, #geoms do
        local g = geoms[i]
        paint_box(bb, x + g.x, by, bw, self.btn_h, false, 4)
        local t = TextWidget:new{ text = names[i], face = face_btn }
        local sz = t:getSize()
        t:paintTo(bb, x + g.x + math.floor((bw - sz.w) / 2),
                  by + math.floor((self.btn_h - sz.h) / 2))
    end
end

---------------------------------------------------------------- 设置

-- 字号档位（单位：点；0 = 自动，按条目多少把屏幕铺满，即原来那种"字很大"）
local SIZE_CHOICES = {
    { 0, "自动" }, { 20, "很小" }, { 24, "小" }, { 28, "中" },
    { 32, "大" }, { 38, "很大" }, { 46, "特大" },
}

local function size_name(pt)
    for _, s in ipairs(SIZE_CHOICES) do
        if s[1] == pt then return s[2] end
    end
    return tostring(pt)
end

function Page:saveConf(upd)
    local c = read_conf()
    for k, v in pairs(upd) do c[k] = v end
    local ok = write_conf(c)
    self:build()
    UIManager:setDirty(self, "full")
    if not ok then
        UIManager:show(InfoMessage:new{ text = _("保存失败：配置文件写不进去"), timeout = 3 })
    end
end

-- 字体选择面板已经删掉：在 PW3 上点开它会卡住整页（列出字体要扫 /usr/java/lib/fonts
-- 和 koreader/fonts，扫描期间界面无响应，看着就是死机）。字体固定用设备默认的
-- 中文字体就够了，需要换只在 homework.conf 里写 font_face，不占屏上入口。

function Page:openSettings()
    local ok, ButtonDialog = pcall(require, "ui/widget/buttondialog")
    if not ok or not ButtonDialog then
        UIManager:show(InfoMessage:new{ text = _("这个 KOReader 版本没有按钮对话框，改不了设置"), timeout = 3 })
        return
    end

    local conf = read_conf()
    local cur_max = tonumber(conf.font_max) or 0
    local dialog

    local btns, row = {}, nil
    for i, s in ipairs(SIZE_CHOICES) do
        local item = {
            text = (s[1] == cur_max and "* " or "  ") .. s[2],
            callback = function()
                UIManager:close(dialog)
                self:saveConf{ font_max = s[1] }
            end,
        }
        if i % 4 == 1 then
            row = { item }
            btns[#btns + 1] = row
        else
            row[#row + 1] = item
        end
    end
    btns[#btns + 1] = {
        { text = _("关闭"), callback = function() UIManager:close(dialog) end },
    }

    -- 不同 KOReader 版本 ButtonDialog 的参数略有差异；万一构造失败，
    -- 宁可弹一句提示，也不能让整页失去响应。
    local ok2, err = pcall(function()
        dialog = ButtonDialog:new{
            title = _("字号：") .. size_name(cur_max) .. _("　（点一下立即预览）"),
            buttons = btns,
        }
        UIManager:show(dialog)
    end)
    if not ok2 then
        log("设置面板打不开：" .. tostring(err))
        UIManager:show(InfoMessage:new{
            text = _("这台设备的 KOReader 版本不支持设置面板，可直接改 homework.conf"),
            timeout = 4,
        })
    end
end

function Page:onTap(_, ges)
    if not ges or not ges.pos then return true end
    local p = ges.pos

    -- 去抖：墨水屏慢，一次按压有时会被放大成多次 tap 事件，
    -- 连勾两次等于互相抵消，看起来像"点了没反应"。1 秒内的重复点击直接丢掉。
    local now = os.time()
    if self.last_tap and now - self.last_tap < 1 then
        log("忽略重复点击（1 秒内）")
        return true
    end
    self.last_tap = now

    local function inside(b)
        return b and p.x >= b.x and p.x <= b.x + b.w and p.y >= b.y and p.y <= b.y + b.h
    end

    if inside(self.btn_mgr) then
        if self.edit then                 -- 整理模式下这一格就是「完成」
            self.edit = false
            self:build()
            UIManager:setDirty(self, "full")
        else
            self:openManage()
        end
        return true
    end
    if inside(self.btn_exit) then
        log("点「看书」，关闭作业页")
        UIManager:close(self)
        return true
    end
    if inside(self.btn_refresh) then
        self.plugin:reload(self)
        return true
    end

    for _, r in ipairs(self.rows) do
        if p.y >= r.y and p.y < r.y + r.h then
            if self.edit then
                self:itemMenu(r.item)
            else
                self.plugin:toggle(self, r.item.idx)
            end
            return true
        end
    end
    return true
end

-- 「管理」面板：日期 / 编辑 / 设置三件事收进一个入口。
-- 名字取「管理」而不是「更多」或「设置」：这三项都是家长要动点什么才用的，
-- 「设置」会让人以为只有字号，日期和编辑就再也找不着；「更多」又太泛。
function Page:openManage()
    local ok, ButtonDialog = pcall(require, "ui/widget/buttondialog")
    if not ok or not ButtonDialog then
        UIManager:show(InfoMessage:new{ text = _("这个 KOReader 版本没有按钮对话框，改不了"), timeout = 3 })
        return
    end
    local day = self.day or os.date("%Y-%m-%d")
    local conf = read_conf()
    local cur_max = tonumber(conf.font_max) or 0
    local dialog
    local btns = {
        { { text = _("看日期（月历）"), callback = function()
            UIManager:close(dialog)
            self.plugin:showCalendar(day:sub(1, 7), day)
        end } },
        { { text = _("编辑这份清单"), callback = function()
            UIManager:close(dialog)
            self.edit = true
            self:build()
            UIManager:setDirty(self, "full")
        end } },
        { { text = _("字号：") .. size_name(cur_max), callback = function()
            UIManager:close(dialog)
            self:openSettings()
        end } },
        { { text = _("关闭"), callback = function() UIManager:close(dialog) end } },
    }
    local ok2, err = pcall(function()
        dialog = ButtonDialog:new{ title = _("管理 · ") .. day, buttons = btns }
        UIManager:show(dialog)
    end)
    if not ok2 then
        log("管理面板打不开：" .. tostring(err))
        UIManager:show(InfoMessage:new{ text = _("管理面板打不开，可改 homework.conf"), timeout = 3 })
    end
end

-- 整理模式里点某条弹出的操作面板。全部只靠点击，不需要打字——
-- Kindle 上没有中文输入法，能「删掉多余的、调顺序、标重点」就已经够用了。
function Page:itemMenu(it)
    local ok, ButtonDialog = pcall(require, "ui/widget/buttondialog")
    if not ok or not ButtonDialog then
        UIManager:show(InfoMessage:new{ text = _("这个 KOReader 版本没有按钮对话框，改不了"), timeout = 3 })
        return
    end
    local dialog
    local function act(op)
        UIManager:close(dialog)
        self.plugin:editOp(self, op, it.idx)
    end
    local title = it.text or ""
    if #title > 18 then title = title:sub(1, 18) .. "…" end
    local btns = {
        { { text = it.hot and _("取消重点") or _("标为重点"),
            callback = function() act("hot") end } },
        { { text = _("上移"), callback = function() act("up") end },
          { text = _("下移"), callback = function() act("down") end } },
        { { text = _("删除这条"), callback = function() act("del") end } },
        { { text = _("取消"), callback = function() UIManager:close(dialog) end } },
    }
    local ok2, err = pcall(function()
        dialog = ButtonDialog:new{ title = title, buttons = btns }
        UIManager:show(dialog)
    end)
    if not ok2 then
        log("条目面板打不开：" .. tostring(err))
        UIManager:show(InfoMessage:new{ text = _("操作面板打不开，可改用手机编辑"), timeout = 3 })
    end
end

---------------------------------------------------------------- 菜单排序：把「作业清单」提到「工具」第一项

-- MenuSorter 只会把插件项追加到子菜单末尾（table.insert），没有优先级字段，
-- 所以排序完再把它挪到所在列表的第一位。全程 pcall，失败不影响菜单。
local function hoist_item(t, target_id, seen, depth)
    if type(t) ~= "table" or seen[t] or (depth or 0) > 10 then return false end
    seen[t] = true
    for i, it in ipairs(t) do
        if type(it) == "table" and it.id == target_id then
            if i > 1 then
                table.remove(t, i)
                table.insert(t, 1, it)
            end
            return true
        end
    end
    for _, it in pairs(t) do
        if type(it) == "table" and hoist_item(it, target_id, seen, (depth or 0) + 1) then
            return true
        end
    end
    return false
end

local function install_menu_hook()
    if MenuSorter._homework_hoisted then return end
    MenuSorter._homework_hoisted = true
    local orig = MenuSorter.sort
    MenuSorter.sort = function(...)
        local result = orig(...)
        pcall(function() hoist_item(result, "homework", {}, 0) end)
        return result
    end
end

---------------------------------------------------------------- 休眠/唤醒钩子

-- 合盖超过 RESUME_MIN_GAP 再打开，才认为是"新一轮使用"，主动显示作业页；
-- 看书时短时间合盖再开，仍然停在原来的书页上，不打扰。
local function install_power_hooks()
    if Device._homework_hooked then return end
    Device._homework_hooked = true

    local orig_before = Device._beforeSuspend
    Device._beforeSuspend = function(self, ...)
        M.suspend_at = os.time()
        return orig_before(self, ...)
    end

    local orig_after = Device._afterResume
    Device._afterResume = function(self, ...)
        local r = orig_after(self, ...)
        pcall(function()
            local gap = os.time() - (M.suspend_at or 0)
            M.suspend_at = nil
            local hour = tonumber(os.date("%H")) or 0
            if hour >= DAY_START and hour < DAY_END and gap >= RESUME_MIN_GAP and M.active then
                log("唤醒（休眠 " .. tostring(gap) .. " 秒），显示作业页")
                M.active:showPage()
            end
        end)
        return r
    end
end

---------------------------------------------------------------- 插件主体

local Homework = WidgetContainer:extend{
    name = "homework",
    is_doc_only = false,
}

function Homework:init()
    local conf = read_conf()
    self.server = (conf.server or DEFAULT_SERVER):gsub("/+$", "")
    M.active = self

    -- 休眠时的「休眠中」方框：默认挪走/去掉，别压住作业内容
    local box_mode = (conf.sleep_box or "off"):lower()
    local box_pos = tonumber(conf.sleep_box_position) or 4
    if box_pos < 1 then box_pos = 1 end
    if box_pos > 25 then box_pos = 25 end
    apply_sleep_screen(box_mode, box_pos)

    log("插件启动 v5，服务器 " .. self.server .. "，scale=" .. tostring(SCALE)
        .. "，sleep_box=" .. box_mode)

    self.ui.menu:registerToMainMenu(self)
    install_menu_hook()
    install_power_hooks()

    -- 只在"书架"界面自动弹出（FileManager 没有 document 字段，阅读器有）
    UIManager:scheduleIn(4, function()
        local h = tonumber(os.date("%H")) or 0
        if h >= DAY_START and h < DAY_END and self.ui and not self.ui.document then
            self:showPage()
        end
    end)
end

function Homework:addToMainMenu(menu_items)
    menu_items.homework = {
        text = _("作业清单"),
        sorting_hint = "tools",
        callback = function() self:showPage() end,
    }
end

function Homework:url(path)
    return self.server .. path .. "?t=" .. tostring(os.time())
end

-- 取数据时先弹一个提示，再做网络请求。
-- 原因：KOReader 是单线程，网络请求会卡住整个界面；服务器不在线时，
-- 屏幕上什么都不动，看起来就像"死机"。先把提示画出来，用户就知道是在等而不是卡了。
function Homework:showPage(day)
    if self.loading then return end
    self.loading = true

    day = day or os.date("%Y-%m-%d")
    local hint = InfoMessage:new{ text = _("正在加载作业…"), timeout = 30 }
    UIManager:show(hint)

    UIManager:scheduleIn(0.3, function()
        local text, err
        -- WiFi 明确没连时，别去等那 5 秒超时，直接告诉用户该开网络
        if network_online() == false then
            err = "网络不通（Kindle 没连上 WiFi）"
        else
            text, err = http_get(self:url("/hw/" .. day))
        end
        self.loading = false
        UIManager:close(hint)

        if not text then
            log("取数据失败：" .. tostring(err))
            -- 出错时给两张卡片：第一行说原因，第二行说该做什么。
            -- 说清楚是为了下一次不用再问"到底哪一步坏了"。
            local why = tostring(err):gsub("|", "/")
            local todo
            if why:find("WiFi") then
                todo = "菜单 → 网络 → 无线网络，连上家里的 WiFi，再点「刷新」"
            elseif why:find("拒绝") then
                todo = "极空间上的看板容器没在跑：极空间 App → Docker → 容器 → 启动 homework，再点「刷新」"
            else
                todo = "确认极空间开机、Kindle 和它同一个 WiFi，再点「刷新」"
            end
            text = "D|" .. day .. "|0|0\n"
                .. "I|0|" .. why .. "|0|0\n"
                .. "I|1|" .. todo .. "|0|0\n"
        end
        if self.page then
            UIManager:close(self.page)
            self.page = nil
        end
        local ok, page = pcall(function()
            return Page:new{ text = text, plugin = self, day = day }
        end)
        if not ok then
            log("页面构建失败：" .. tostring(page))
            return
        end
        self.page = page
        UIManager:show(page, "full")
        log("显示作业页 " .. day .. "，条目=" .. tostring(#page.data.items)
            .. "，字号=" .. tostring(page.fs_px) .. "px")
    end)
end

-- 月历：先取这个月哪几天有作业（完成数/总数），再交给 CalPage 画。
function Homework:showCalendar(month, day)
    if self.loading then return end
    self.loading = true
    month = month or os.date("%Y-%m")

    local hint = InfoMessage:new{ text = _("正在读取日历…"), timeout = 30 }
    UIManager:show(hint)
    UIManager:scheduleIn(0.3, function()
        local text, err
        if network_online() == false then
            err = "网络不通（Kindle 没连上 WiFi）"
        else
            text, err = http_get(self:url("/cal/" .. month))
        end
        self.loading = false
        UIManager:close(hint)
        if not text then
            log("取日历失败：" .. tostring(err))
            UIManager:show(InfoMessage:new{ text = _("日历读不出来，检查 WiFi 或服务器"), timeout = 3 })
            return
        end

        local has = {}
        for line in text:gmatch("[^\n]+") do
            local ds, dn, tt = line:match("^C|([%d%-]+)|(%d+)|(%d+)")
            if ds then has[ds] = { tonumber(dn) or 0, tonumber(tt) or 0 } end
        end
        if self.cal then
            UIManager:close(self.cal)
            self.cal = nil
        end
        local ok, page = pcall(function()
            return CalPage:new{
                month = month, plugin = self, has = has,
                day = day or os.date("%Y-%m-%d"),
                today = os.date("%Y-%m-%d"),
            }
        end)
        if not ok then
            log("日历页构建失败：" .. tostring(page))
            return
        end
        self.cal = page
        UIManager:show(page, "full")
    end)
end

function Homework:reload(page)
    local hint = InfoMessage:new{ text = _("正在刷新…"), timeout = 30 }
    UIManager:show(hint)
    UIManager:scheduleIn(0.3, function()
        local day = page.day or os.date("%Y-%m-%d")
        local text, err = http_get(self:url("/hw/" .. day))
        UIManager:close(hint)
        if self.page ~= page then return end       -- 期间已经退出作业页，别再画了
        if not text then
            log("刷新失败：" .. tostring(err))
            UIManager:show(InfoMessage:new{ text = _("刷新失败，检查网络"), timeout = 3 })
            return
        end
        self:applyText(page, text)
    end)
end

-- 整理模式里的删/重点/上移/下移，服务端做完回一份新的 /hw 文本
function Homework:editOp(page, op, idx)
    local day = page.day or os.date("%Y-%m-%d")
    local hint = InfoMessage:new{ text = _("正在保存…"), timeout = 15 }
    UIManager:show(hint)
    UIManager:scheduleIn(0.2, function()
        local text, err = http_get(self:url("/ed/" .. day .. "/" .. tostring(op)
                                            .. "/" .. tostring(idx)))
        UIManager:close(hint)
        if self.page ~= page then return end
        if not text then
            log("编辑失败：" .. tostring(err))
            UIManager:show(InfoMessage:new{ text = _("没同步上，检查 WiFi 或服务器"), timeout = 3 })
            return
        end
        self:applyText(page, text)
    end)
end

function Homework:toggle(page, idx)
    -- 先本地翻转并重绘：墨水屏上点完立刻有反馈，不必干等网络。
    -- 服务器回包后再用它的结果覆盖；失败则回滚，并提示一句。
    local target
    for _, it in ipairs(page.data.items) do
        if it.idx == idx then target = it end
    end
    local function flip(mark)
        if not target then return end
        target.done = mark
        page.data.done = math.max(0, page.data.done + (mark and 1 or -1))
        page:build()
        UIManager:setDirty(page, "ui")
    end
    if target then
        local want = not target.done
        local before = target.done
        flip(want)

        local day = page.day or os.date("%Y-%m-%d")
        local text, err = http_get(self:url("/tg/" .. day .. "/" .. tostring(idx)))
        if not text then
            log("勾选失败：" .. tostring(err))
            flip(before)                       -- 回滚到原状态
            UIManager:show(InfoMessage:new{
                text = _("没同步上，检查 WiFi 或服务器"),
                timeout = 3,
            })
            return
        end
        self:applyText(page, text)
        return
    end

    local day = page.day or os.date("%Y-%m-%d")
    local text, err = http_get(self:url("/tg/" .. day .. "/" .. tostring(idx)))
    if not text then
        log("勾选失败：" .. tostring(err))
        return
    end
    self:applyText(page, text)
end

function Homework:applyText(page, text)
    page.data = parse(text)
    page:build()
    UIManager:setDirty(page, "full")
end

function Homework:stop()
    if M.active == self then M.active = nil end
    log("插件退出")
end

return Homework
