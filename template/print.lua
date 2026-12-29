-- Pandoc filter: adapt web article content for print.
-- * Links become their text plus a note that shows the address
--   (except inside headings, tables and captions, where notes cannot go: there the text stays plain).
-- * Image paths are resolved against IMAGE_ROOT (the article's greyscale image folder).

local image_root = os.getenv("IMAGE_ROOT") or ""

local function strip_links(el)
  return el:walk({
    Link = function(l) return l.content end,
    Note = function(_) return {} end,
  })
end

local function url_note(url)
  local bare = url:gsub("^https?://", ""):gsub("/$", "")
  -- \url breaks long addresses at / and . ; escape what TeX would otherwise eat
  local esc = bare:gsub("\\", "/"):gsub("([%%#{}])", "\\%1")
  return pandoc.Note({ pandoc.Plain({ pandoc.RawInline("latex", "\\url{" .. esc .. "}") }) }), bare
end

local first = {
  -- an image alone in its paragraph but with no caption is not made a figure by pandoc,
  -- and would be indented like text; make it a figure so it is set like the others
  Para = function(el)
    local imgs, other = 0, false
    for _, x in ipairs(el.content) do
      if x.t == "Image" then imgs = imgs + 1
      elseif x.t ~= "Space" and x.t ~= "SoftBreak" and x.t ~= "LineBreak" then other = true end
    end
    if imgs == 1 and not other then
      for _, x in ipairs(el.content) do
        if x.t == "Image" then return pandoc.Figure({ pandoc.Plain({ x }) }) end
      end
    end
  end,
  Header = strip_links,
  Table = strip_links,
  Figure = strip_links,
  Image = function(el)
    if el.src:match("^%a+://") then  -- never downloaded: leave a visible marker instead
      return pandoc.Emph({ pandoc.Str("[Image missing]") })
    end
    if image_root ~= "" and not el.src:match("^/") then
      el.src = image_root .. "/" .. el.src
    end
    local fh = io.open(el.src, "r")  -- an image that could not be converted
    if not fh then return pandoc.Emph({ pandoc.Str("[Image missing]") }) end
    fh:close()
    return el
  end,
}

-- Characters the main font lacks:
--   CJK runs are set in a CJK font (\cjk), sub/superscript digits and vulgar fractions are rebuilt,
--   emoji and invisible formatting characters are dropped.
local function is_cjk(c)
  return (c >= 0x3000 and c <= 0x30FF) or (c >= 0x31F0 and c <= 0x31FF) or (c >= 0x3400 and c <= 0x4DBF)
      or (c >= 0x4E00 and c <= 0x9FFF) or (c >= 0xAC00 and c <= 0xD7AF) or (c >= 0xF900 and c <= 0xFAFF)
      or (c >= 0xFF00 and c <= 0xFFEF)
end

local function is_dropped(c)
  return (c >= 0x1F000 and c <= 0x1FAFF) or c == 0xFE0E or c == 0xFE0F or c == 0xFFFC or c == 0x200D
end

local special = {}
for i = 0, 9 do
  special[0x2080 + i] = "\\textsubscript{" .. i .. "}"
end
for i, c in ipairs({ 0x2070, 0x00B9, 0x00B2, 0x00B3, 0x2074, 0x2075, 0x2076, 0x2077, 0x2078, 0x2079 }) do
  if c > 0x00B3 or c == 0x2070 then special[c] = "\\textsuperscript{" .. (i - 1) .. "}" end
end
for c, f in pairs({ [0x2153] = "1/3", [0x2154] = "2/3", [0x2155] = "1/5", [0x2156] = "2/5", [0x2157] = "3/5",
                   [0x2158] = "4/5", [0x2159] = "1/6", [0x215A] = "5/6", [0x215B] = "1/8", [0x215C] = "3/8",
                   [0x215D] = "5/8", [0x215E] = "7/8" }) do
  local a, b = f:match("(%d)/(%d)")
  special[c] = "\\textsuperscript{" .. a .. "}\\kern-0.05em/\\kern-0.05em\\textsubscript{" .. b .. "}"
end

local function fix_chars(el)
  local text = el.text
  local needs = false
  for _, c in utf8.codes(text) do
    if is_cjk(c) or is_dropped(c) or special[c] then needs = true break end
  end
  if not needs then return nil end
  local out, run, kind = pandoc.List(), {}, nil
  local function flush()
    if #run == 0 then return end
    local piece = table.concat(run)
    if kind == "cjk" then
      out:insert(pandoc.RawInline("latex", "\\cjk{" .. piece .. "}"))
    else
      out:insert(pandoc.Str(piece))
    end
    run = {}
  end
  for _, c in utf8.codes(text) do
    if is_dropped(c) then
      -- skip
    elseif special[c] then
      flush(); kind = nil
      out:insert(pandoc.RawInline("latex", special[c]))
    else
      local k = is_cjk(c) and "cjk" or "text"
      if kind ~= nil and k ~= kind then flush() end
      kind = k
      run[#run + 1] = utf8.char(c)
    end
  end
  flush()
  return out
end

local seen = {}  -- note each address only the first time it appears in an article

local second = {
  Str = fix_chars,
  Link = function(el)
    local url = el.target
    if url:match("^#") or url:match("^mailto:") or url:match("^javascript:") then
      return el.content
    end
    local note, bare = url_note(url)
    local text = pandoc.utils.stringify(el.content)
    if text == url or text == bare or text == bare .. "/" then
      return pandoc.RawInline("latex", "\\url{" .. bare:gsub("\\", "/"):gsub("([%%#{}])", "\\%1") .. "}")
    end
    local out = pandoc.List(el.content)
    if not seen[bare] then
      seen[bare] = true
      out:insert(note)
    end
    return out
  end,
}

return { first, second }
