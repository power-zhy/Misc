#!/usr/bin/python3
# -*- coding:utf-8 -*-

import codecs
import concurrent.futures
import datetime
import json
import logging
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from configparser import ConfigParser
from http import client
from bs4 import BeautifulSoup
from bs4.element import Tag
from bs4.element import NavigableString
from bs4.element import Comment
from PIL import Image


TITLE_REGEX = re.compile(r"【喷嚏图卦(\d{8})】\S.*$")
CATALOG_TITLE_REGEX = re.compile(r"^【喷嚏图卦(\d{8})】\S.*$")
SUBTITLE_REGEX = re.compile(r"^【(\d{0,2})】(.*)")
IMG_EXT_REGEX = re.compile(r"^data:image/(\w+);|\.(\w+)$|\.(\w+)\?")
IMG_FORMAT_MAP = {"jpeg": "jpg"}
BR_REGEX = re.compile(r"<\s*br\s*/?\s*>", re.I)
META_CHARSET_REGEX = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([\w.:-]+)", re.I)
UNIT_TO_PX = {
	None: 1.0,
	"": 1.0,
	"px": 1.0,
	"em": 16.0,
	"ex": 8.0,
	"in": 96.0,
	"cm": 37.8,
	"mm": 3.78,
	"pt": 1.33,
	"pc": 16.0,
}
ENCODING_ALIASES = {
	"gb2312": "gb18030",
	"gbk": "gb18030",
	"x-gbk": "gb18030",
}
MAX_CATALOG_PAGES = 100


class TuguaError(Exception):
	pass


def get_py_path():
	path = os.path.realpath(os.path.abspath(sys.argv[0]))
	if os.path.isdir(path):
		return path
	elif os.path.isfile(path):
		return os.path.dirname(path)
	else:
		return None


def _parse_title(title, date_str):
	match = TITLE_REGEX.search(title)
	if not match:
		raise TuguaError("No title found!\n  Title tag is '{}'.".format(title))
	if date_str and match.group(1) != date_str:
		raise TuguaError("Date mismatch!\n  Input is '{}', actual is '{}'.".format(date_str, match.group(1)))
	return match.group(0).strip()


def _encode_url_path(path):
	path = os.path.normpath(path)
	return path.replace("\\", "/")


class TuguaConverter:
	def __init__(self, config, logger):
		self.config = config
		self.logger = logger
		self.base_url = None
		self.urlswitch = None

	def _get_absolute_url(self, url):
		if url.startswith("data:"):
			return url
		if url.startswith("http://http://") or url.startswith("http://https://"):
			url = url[7:]
		elif url.startswith("https://http://") or url.startswith("https://https://"):
			url = url[8:]
		if self.base_url is None:
			return url
		url = urllib.parse.urljoin(self.base_url, url)
		res = urllib.parse.urlparse(url)
		path = _encode_url_path(res.path)
		return urllib.parse.urlunparse((res.scheme, res.netloc, path, res.params, res.query, res.fragment))

	def _switch_url(self, url):
		if self.urlswitch is None:
			switches = []
			data = self.config["NETWORK"].get("URLSwitch", "")
			if data:
				for switch in data.strip().split(","):
					pair = switch.split("->")
					if len(pair) != 2:
						raise TuguaError("Config Error!\n  Invalid URL switch '{}'.".format(switch))
					switches.append((pair[0].strip(), pair[1].strip()))
			self.urlswitch = sorted(switches, key=lambda item: len(item[0]), reverse=True)
		for key, value in self.urlswitch:
			url = url.replace(key, value)
		return url

	def _ask_continue(self):
		if not self.config["CORRECTION"].getboolean("PromptOnUnsure"):
			return
		try:
			input("Continue? ")
		except EOFError:
			self.logger.warning("No interactive input available, continue automatically.")

	def down_url(self, url, path, override=None, referer=None, hook=None):
		url = self._get_absolute_url(url)
		url = self._switch_url(url)
		if override is None:
			override = self.config["NETWORK"].getboolean("OverrideFile")
		if os.path.isfile(path) and os.path.getsize(path) > 0 and not override:
			self.logger.info("File {} already exists, skip downloading.".format(path))
			return True
		parent = os.path.dirname(path)
		if parent:
			os.makedirs(parent, exist_ok=True)
		self.logger.info("Downloading {} to {} ...".format(url, path))
		refer = self.config["NETWORK"].get("Referer", "")
		if referer is not None:
			refer = referer
		elif self.base_url is not None:
			refer = self.base_url
		headers = {"User-Agent": self.config["NETWORK"]["UserAgent"]}
		if refer:
			headers["Referer"] = refer
		timeout = self.config["NETWORK"].getint("DownloadTimeout")
		for retry in range(self.config["NETWORK"].getint("DownloadMaxRetry")):
			data = b""
			try:
				request = urllib.request.Request(url, headers=headers)
				with urllib.request.urlopen(request, timeout=timeout) as url_data:
					data = url_data.read()
					if data and hook:
						data = hook(url, data)
				if data:
					tmp_path = path + ".part"
					with open(tmp_path, "wb") as file_data:
						file_data.write(data)
					os.replace(tmp_path, path)
					return True
				self.logger.warning("Download {} returned empty data.".format(url))
			except socket.timeout:
				self.logger.warning("Download {} timed out.".format(url))
			except urllib.error.URLError as err:
				if isinstance(err, urllib.error.HTTPError) and err.code == 403 and "Referer" in headers:
					del headers["Referer"]
				else:
					self.logger.warning("Download URLError: {}".format(str(err)))
			except client.IncompleteRead as err:
				if retry > 0 and url.startswith("https://"):
					url = "http://" + url[8:]
				else:
					self.logger.warning("Download IncompleteRead: {}".format(str(err)))
			except OSError as err:
				self.logger.warning("Download OSError: {}".format(str(err)))
		self.logger.error("Download {} to {} failed.".format(url, path))
		return False

	def _detect_charset(self, data):
		if isinstance(data, str):
			return None
		if data.startswith(codecs.BOM_UTF8):
			return "utf-8-sig"
		if data.startswith(codecs.BOM_UTF16_LE) or data.startswith(codecs.BOM_UTF16_BE):
			return "utf-16"
		match = META_CHARSET_REGEX.search(data[:8192])
		if match:
			return match.group(1).decode("ascii", "ignore")
		return None

	def parse_html(self, data):
		parser = self.config["TUGUA"]["HtmlParser"]
		if isinstance(data, str):
			return BeautifulSoup(BR_REGEX.sub("<br />", data), parser)
		candidates = []
		declared = self._detect_charset(data)
		if declared:
			candidates.append(declared)
		else:
			candidates.extend(["utf-8", "utf-8-sig"])
		candidates.extend(self.config["TUGUA"].get("SrcEncoding", "").split())
		candidates.extend(["utf-8", "gb18030"])
		seen = set()
		for enc in candidates:
			enc = ENCODING_ALIASES.get(enc.strip().lower(), enc.strip())
			if not enc or enc.lower() in seen:
				continue
			seen.add(enc.lower())
			try:
				text = data.decode(enc)
			except (LookupError, UnicodeDecodeError) as err:
				self.logger.warning("Try to decode using '{}' failed: {}".format(enc, str(err)))
				continue
			text = BR_REGEX.sub("<br />", text)
			self.logger.info("Decoding success by '{}'".format(enc))
			return BeautifulSoup(text, parser)
		return BeautifulSoup(data, parser)

	def _parse_dimension(self, value):
		match = re.match(r"^\s*(\d+(?:\.\d+)?)\s*(px|em|ex|in|cm|mm|pt|pc)?\s*$", str(value), re.I)
		if not match:
			return None
		factor = UNIT_TO_PX.get((match.group(2) or "").lower(), 1.0)
		return int(round(float(match.group(1)) * factor))

	def _get_obj_size(self, tag):
		width = None
		height = None
		if tag.get("width"):
			width = self._parse_dimension(tag.get("width"))
		if tag.get("height"):
			height = self._parse_dimension(tag.get("height"))
		style = tag.get("style")
		if not style:
			return (width, height)
		style = style.lower()
		if width is None:
			match = re.search(r"(?:^|[^\w\-])width\s*:\s*(\d+(?:\.\d+)?)\s*(px|em|ex|in|cm|mm|pt|pc)?\s*(?=;|!|$)", style)
			if match:
				unit = (match.group(2) or "").lower()
				width = int(round(float(match.group(1)) * UNIT_TO_PX.get(unit, 1.0)))
		if height is None:
			match = re.search(r"(?:^|[^\w\-])height\s*:\s*(\d+(?:\.\d+)?)\s*(px|em|ex|in|cm|mm|pt|pc)?\s*(?=;|!|$)", style)
			if match:
				unit = (match.group(2) or "").lower()
				height = int(round(float(match.group(1)) * UNIT_TO_PX.get(unit, 1.0)))
		return (width, height)

	def analyze(self, tag_src, soup_tmpl, stop_func=None, search_sibling=True):
		tag_start = tag_src
		tag_stop = None

		def convert_object(tag):
			if not isinstance(tag, Tag) or tag.name not in ("object", "embed"):
				raise TuguaError("Tag Error!\n  Expect 'object' or 'embed' but actual is '{}'.".format(tag))
			for child in tag.children:
				if isinstance(child, Tag) and child.name in ("object", "embed"):
					return convert_object(child)
			tag_type = (tag.get("type") or "").strip()
			if not tag_type:
				self.logger.warning("No object type found in '{}'.".format(tag))
				return None
			if tag_type.lower() == "application/x-shockwave-flash":
				(width, height) = self._get_obj_size(tag)
				src = tag.get("data") if tag.name == "object" else tag.get("src")
				vars = tag.get("flashvars") or ""
				for child in tag.children:
					if isinstance(child, Tag) and child.name == "param":
						name = child.get("name")
						value = child.get("value")
						if not name or not value:
							continue
						name = name.lower()
						if name in ("movie", "data", "src"):
							src = value
						elif name == "width":
							width = self._parse_dimension(value)
						elif name == "height":
							height = self._parse_dimension(value)
						elif name == "flashvars":
							vars = vars + "&" + value if vars else value
				if not src:
					self.logger.warning("Invalid flash url in '{}'.".format(tag))
					return None
				if vars:
					if src.find("?") >= 0:
						src = src + "&" + vars
					else:
						src = src + "?" + vars
				result = soup_tmpl.new_tag("embed")
				result["type"] = "application/x-shockwave-flash"
				result["src"] = self._get_absolute_url(src)
				if width:
					result["width"] = width
				if height:
					result["height"] = height
				result["allowFullScreen"] = "true"
				return result
			if tag_type.lower().startswith("image/"):
				src = tag.get("data")
				for child in tag.children:
					if isinstance(child, Tag) and child.name == "param":
						name = child.get("name")
						value = child.get("value")
						if value and name in ("movie", "src"):
							src = value
				if not src:
					self.logger.warning("Invalid image url in '{}'.".format(tag))
					return None
				result = soup_tmpl.new_tag("img")
				result["alt"] = ""
				result["src"] = self._get_absolute_url(src)
				return result
			self.logger.warning("Unrecognized object '{}' in '{}'.".format(tag_type, tag))
			return None

		def convert_para(tag):
			if not isinstance(tag, Tag) or tag.name not in ("div", "p"):
				raise TuguaError("Tag Error!\n  Expect 'div' or 'p' but actual is '{}'.".format(tag))
			result = tag_convert(tag, ignore_root=True)
			if result is not None:
				result.name = "p"
			return result

		def convert_br(tag):
			if not isinstance(tag, Tag) or tag.name != "br":
				raise TuguaError("Tag Error!\n  Expect 'br' but actual is '{}'.".format(tag))
			return soup_tmpl.new_tag("br")

		def convert_img(tag):
			if not isinstance(tag, Tag) or tag.name != "img":
				raise TuguaError("Tag Error!\n  Expect 'img' but actual is '{}'.".format(tag))
			src = tag.get("data-src") or tag.get("data-original") or tag.get("src")
			if not src:
				self.logger.warning("Invalid image url in '{}'.".format(tag))
				return None
			if src.lower().startswith("file:"):
				return None
			result = soup_tmpl.new_tag("img")
			result["alt"] = ""
			result["src"] = self._get_absolute_url(src)
			return result

		def convert_link(tag):
			if not isinstance(tag, Tag) or tag.name != "a":
				raise TuguaError("Tag Error!\n  Expect 'a' but actual is '{}'.".format(tag))
			href = tag.get("href")
			result = tag_convert(tag, ignore_root=True)
			if href and result is not None:
				result.name = "a"
				result["href"] = self._get_absolute_url(href)
			elif result is not None:
				self.logger.warning("Unrecognized link in '{}'.".format(tag))
			return result

		def convert_table(tag):
			if not isinstance(tag, Tag) or tag.name != "table":
				raise TuguaError("Tag Error!\n  Expect 'table' but actual is '{}'.".format(tag))
			result = soup_tmpl.new_tag("table")
			caption = None

			def append_row(row_tag):
				row = soup_tmpl.new_tag("tr")
				for ch in list(row_tag.contents):
					if isinstance(ch, Tag) and ch.name in ("th", "td"):
						item = tag_convert(ch, ignore_root=True)
						item.name = ch.name
						row.append(item)
				result.append(row)

			for child in list(tag.contents):
				if not isinstance(child, Tag):
					continue
				if child.name == "caption":
					caption = tag_convert(child, ignore_root=True)
					if caption is not None:
						caption.name = child.name
				elif child.name == "tr":
					append_row(child)
				elif child.name in ("thead", "tbody", "tfoot"):
					for row_tag in child.find_all("tr", recursive=False):
						append_row(row_tag)
			if caption is not None:
				result.insert(0, caption)
			return result

		def convert_frame(tag):
			if not isinstance(tag, Tag) or tag.name != "iframe":
				raise TuguaError("Tag Error!\n  Expect 'iframe' but actual is '{}'.".format(tag))
			(width, height) = self._get_obj_size(tag)
			src = tag.get("data-src") or tag.get("data-original") or tag.get("src")
			if src and re.match(self.config["SOURCECONF"]["IframeSrcRegex"], src):
				result = soup_tmpl.new_tag("embed")
				result["type"] = "application/x-shockwave-flash"
				result["src"] = self._get_absolute_url(src)
				if width:
					result["width"] = width
				if height:
					result["height"] = height
				result["allowFullScreen"] = "true"
				return result
			if src:
				src = self._get_absolute_url(src)
				self.logger.error("Frame '{}' converted into link.".format(src))
				self._ask_continue()
				result = soup_tmpl.new_tag("a")
				result["href"] = src
				result.string = src
				return result
			self.logger.warning("Unrecognized frame in '{}'.".format(tag))
			return None

		def convert_str(tag):
			if not isinstance(tag, NavigableString):
				raise TuguaError("Tag Error!\n  Expect string but actual is '{}'.".format(tag))
			string = tag.strip().replace("\ufeff", "")
			if string:
				return soup_tmpl.new_string(string)
			return None

		convert_map = {
			"object": convert_object,
			"embed": convert_object,
			"div": convert_para,
			"p": convert_para,
			"br": convert_br,
			"img": convert_img,
			"a": convert_link,
			"table": convert_table,
			"iframe": convert_frame,
		}

		def tag_convert(tag, ignore_root=False):
			nonlocal tag_stop
			if tag_start != tag and tag_start not in tag.parents and stop_func and stop_func(tag):
				tag_stop = tag
				return None
			if isinstance(tag, Comment):
				return None
			if isinstance(tag, NavigableString):
				return convert_str(tag)
			if tag.name in ("script", "style", "noscript", "template"):
				return None
			if not ignore_root and tag.name in convert_map:
				return convert_map[tag.name](tag)
			result = soup_tmpl.new_tag("")
			for child in list(tag.contents):
				dest = tag_convert(child)
				if dest is not None:
					if isinstance(dest, Tag) and dest.name == "":
						for ch in list(dest.contents):
							result.append(ch)
					else:
						result.append(dest)
				if tag_stop:
					break
			return result

		tag_dest = soup_tmpl.new_tag("div")
		while tag_src is not None:
			tag_new = tag_convert(tag_src)
			if tag_new is not None:
				if isinstance(tag_new, Tag) and tag_new.name == "":
					for child in list(tag_new.contents):
						tag_dest.append(child)
				else:
					tag_dest.append(tag_new)
			if not search_sibling or tag_stop:
				break
			while not tag_src.next_sibling and tag_src.parent:
				tag_src = tag_src.parent
			tag_src = tag_src.next_sibling
		return (tag_dest, tag_stop)

	def _image_ext(self, url, image_format):
		if image_format:
			ext = image_format.lower()
			if ext in IMG_FORMAT_MAP:
				ext = IMG_FORMAT_MAP[ext]
			return ext
		match = IMG_EXT_REGEX.search(url)
		if match:
			ext = match.group(1) or match.group(2) or match.group(3)
			if ext:
				ext = ext.lower()
				return IMG_FORMAT_MAP.get(ext, ext)
		self.logger.warning("No extension found for image '{}', default to '{}'.".format(url, self.config["CORRECTION"]["DefaultImgExt"]))
		return self.config["CORRECTION"]["DefaultImgExt"]

	def _image_file_exists(self, img_dir, filename):
		if not filename:
			return False
		path = os.path.join(img_dir, filename)
		return os.path.isfile(path) and os.path.getsize(path) > 0

	def _fetch_image(self, url, img_dir):
		match = IMG_EXT_REGEX.search(url)
		ext = (match.group(1) or match.group(2) or match.group(3)) if match else None
		suffix = "." + ext.lower() if ext else ".img"
		path = os.path.join(img_dir, ".tugua_{}{}".format(uuid.uuid4().hex, suffix))
		if not self.down_url(url, path):
			return None
		image_format = None
		width = 0
		height = 0
		try:
			with Image.open(path) as img:
				image_format = img.format
				(width, height) = img.size
		except OSError as err:
			self.logger.error("Can't recognize image file '{}': {}".format(path, str(err)))
		is_face = width > 0 and height > 0 and width <= self.config["CORRECTION"].getint("FaceImgWidthMax") and height <= self.config["CORRECTION"].getint("FaceImgHeightMax")
		return {"path": path, "format": image_format, "is_face": is_face}

	def _prepare_images(self, roots, img_dir, img_info):
		if not self.config["TUGUA"].getboolean("DownloadImg"):
			return {}
		images = img_info.setdefault("images", {})
		faces = img_info.setdefault("faces", {})
		urls = []
		seen = set()
		for root in roots:
			for tag in root.find_all("img"):
				url = (tag.get("src") or "").strip()
				if not url or url.startswith("file:") or url in seen:
					continue
				seen.add(url)
				urls.append(url)
		pending_urls = []
		for url in urls:
			filename = images.get(url)
			if self._image_file_exists(img_dir, filename):
				continue
			if filename:
				images.pop(url, None)
				faces.pop(url, None)
			pending_urls.append(url)
		if not pending_urls:
			return {}
		max_workers = max(1, self.config["NETWORK"].getint("ThreadCount", fallback=1))
		pending = {}
		with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
			futures = {executor.submit(self._fetch_image, url, img_dir): url for url in pending_urls}
			for future in concurrent.futures.as_completed(futures):
				url = futures[future]
				try:
					info = future.result()
				except Exception as err:
					self.logger.error("Image download failed for {}: {}".format(url, str(err)))
					continue
				if info is not None:
					pending[url] = info
		return pending

	def _write_image(self, tag, url, info, img_dir, img_prefix, counter, img_info):
		images = img_info.setdefault("images", {})
		faces = img_info.setdefault("faces", {})
		ext = self._image_ext(url, info.get("format"))
		is_face = bool(info.get("is_face"))
		if is_face:
			index = len(faces) + 1
			while True:
				filename = "{}_{:02}.{}".format(self.config["IDENT"]["Face"], index, ext)
				if filename not in faces.values():
					break
				index += 1
		else:
			filename = "{}_{:02}.{}".format(img_prefix, counter["count"] + 1, ext)
		final_path = os.path.join(img_dir, filename)
		try:
			os.replace(info["path"], final_path)
		except OSError as err:
			self.logger.error("Can't move image '{}' to '{}': {}".format(info["path"], final_path, str(err)))
			try:
				os.remove(info["path"])
			except OSError:
				pass
			return None
		images[url] = filename
		if is_face:
			faces[url] = filename
		else:
			counter["count"] += 1
		return (filename, is_face)

	def format(self, tag_src, soup_tmpl, img_dir="", img_info=None, pending_images=None, counter=None, section_id="", has_subtitle=False):
		if img_info is None:
			img_info = {}
		if pending_images is None:
			pending_images = {}
		if counter is None:
			counter = {"count": 0}
		images = img_info.setdefault("images", {})
		faces = img_info.setdefault("faces", {})
		img_prefix = section_id or self.config["IDENT"]["Prologue"]
		dest = soup_tmpl.new_tag("div")
		if section_id:
			dest["id"] = section_id
		last_string = ""
		last_para = soup_tmpl.new_tag("p")

		def complete_last_string():
			nonlocal last_string
			nonlocal last_para
			if last_string:
				last_para.append(soup_tmpl.new_string(last_string.strip()))
				last_string = ""

		def complete_last_para():
			nonlocal last_string
			nonlocal last_para
			complete_last_string()
			if last_para.contents:
				dest.append(last_para)
				last_para = soup_tmpl.new_tag("p")

		def append_remote_image(tag, is_face=False):
			if is_face:
				tag["class"] = self.config["IDENT"]["Face"]
				complete_last_string()
				last_para.append(tag)
			else:
				complete_last_para()
				dest.append(tag.wrap(soup_tmpl.new_tag("p")))

		if not tag_src.contents:
			return dest
		for tag in list(tag_src.contents):
			if isinstance(tag, NavigableString):
				last_string += tag.strip()
			elif tag.name == "embed":
				complete_last_para()
				dest.append(tag.wrap(soup_tmpl.new_tag("p")))
			elif tag.name == "img":
				if not self.config["TUGUA"].getboolean("DownloadImg"):
					complete_last_string()
					last_para.append(tag)
					continue
				url = (tag.get("src") or "").strip()
				if not url or url.startswith("file:"):
					if url:
						self.logger.warning("Illegal image url '{}', ignored.".format(url))
					continue
				filename = images.get(url)
				if self._image_file_exists(img_dir, filename):
					tag["src"] = filename
					append_remote_image(tag, is_face=url in faces)
					continue
				if filename:
					images.pop(url, None)
					faces.pop(url, None)
				info = pending_images.pop(url, None)
				if info is not None:
					result = self._write_image(tag, url, info, img_dir, img_prefix, counter, img_info)
					if result is not None:
						filename, is_face = result
						tag["src"] = filename
						append_remote_image(tag, is_face=is_face)
						continue
					append_remote_image(tag, is_face=bool(info.get("is_face")))
				else:
					append_remote_image(tag, is_face=url in faces)
			elif tag.name == "a":
				temp = self.format(tag, soup_tmpl, img_dir=img_dir, img_info=img_info, pending_images=pending_images, counter=counter, section_id=section_id)
				link_contents = []
				for child in list(temp.contents):
					for ch in getattr(child, "contents", []):
						if isinstance(ch, NavigableString) or (isinstance(ch, Tag) and ch.name == "img" and (ch.get("src") or "").startswith(self.config["IDENT"]["Face"])):
							link_contents.append(ch)
						else:
							if link_contents:
								link_tag = soup_tmpl.new_tag("a")
								link_tag["href"] = tag.get("href") or ""
								for content in link_contents:
									link_tag.append(content)
								complete_last_string()
								last_para.append(link_tag)
								link_contents = []
							if isinstance(ch, Tag) and ch.name in ("img", "embed"):
								complete_last_para()
								dest.append(child)
							else:
								raise TuguaError("Content Error!\n  Multiple object found in link '{}'.".format(tag))
					if link_contents:
						link_tag = soup_tmpl.new_tag("a")
						link_tag["href"] = tag.get("href") or ""
						for content in link_contents:
							link_tag.append(content)
						complete_last_string()
						last_para.append(link_tag)
						link_contents = []
			elif tag.name == "p":
				complete_last_para()
				temp = self.format(tag, soup_tmpl, img_dir=img_dir, img_info=img_info, pending_images=pending_images, counter=counter, section_id=section_id)
				for child in list(temp.contents):
					dest.append(child)
			elif tag.name == "table":
				complete_last_para()
				dest.append(tag)
			elif tag.name == "br":
				complete_last_para()
			else:
				raise TuguaError("Content Error!\n  Unrecognized tag found: '{}'.".format(tag))
		complete_last_para()
		if has_subtitle:
			if not dest.contents or not isinstance(dest.contents[0], Tag) or dest.contents[0].name != "p":
				raise TuguaError("Content Error!\n  No subtitle found in section '{}'.".format(tag_src))
			dest.contents[0]["class"] = self.config["IDENT"]["Subtitle"]
			dest["class"] = self.config["IDENT"]["Section"]
		return dest

	def _source_hook(self, url, data):
		def hook_replace(payload, args):
			pair = args.split("->")
			if len(pair) != 2:
				raise TuguaError("Config Error!\n  Invalid source hook arguments '{}'.".format(args))
			return payload.replace(pair[0].strip().encode(encoding="UTF-8"), pair[1].strip().encode(encoding="UTF-8"))

		def hook_regex(payload, args):
			pair = args.split("->")
			if len(pair) != 2:
				raise TuguaError("Config Error!\n  Invalid source hook arguments '{}'.".format(args))
			return re.sub(pair[0].strip().encode(encoding="UTF-8"), pair[1].strip().encode(encoding="UTF-8"), payload)

		hook_map = {
			"replace": hook_replace,
			"regex": hook_regex,
		}
		for key, args in self.config["SOURCEHOOK"].items():
			pair = key.split("@")
			if len(pair) != 2:
				raise TuguaError("Config Error!\n  Invalid source hook key '{}'.".format(key))
			if pair[0].strip().lower() in url.lower():
				hook_func = hook_map.get(pair[1].strip())
				if not hook_func:
					raise TuguaError("Config Error!\n  Invalid source hook key '{}'.".format(key))
				self.logger.info("Applying hook to '{}' using '{}' ...".format(url, key))
				data = hook_func(data, args)
		return data

	def _load_tmp(self, tmp_path):
		if not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) <= 0:
			return {}
		try:
			with open(tmp_path, "r", encoding="utf-8") as tmp_file:
				data = json.load(tmp_file)
		except (OSError, ValueError) as err:
			self.logger.warning("Can't read tmp file '{}': {}".format(tmp_path, str(err)))
			return {}
		return data if isinstance(data, dict) else {}

	def _save_tmp(self, tmp_path, data):
		parent = os.path.dirname(tmp_path)
		if parent:
			os.makedirs(parent, exist_ok=True)
		tmp_new = tmp_path + ".new"
		with open(tmp_new, "w", encoding="utf-8") as tmp_file:
			json.dump(data, tmp_file, ensure_ascii=False, indent=1)
		os.replace(tmp_new, tmp_path)

	def _find_content_tags(self, src, head_regex, tail_regex):
		start_tag = src.find(string=head_regex)
		if start_tag is not None:
			while not isinstance(start_tag, Tag) or start_tag.name == "a":
				if start_tag.parent is None:
					start_tag = None
					break
				start_tag = start_tag.parent
		end_tag = src.find(string=tail_regex)
		if end_tag is not None:
			while not isinstance(end_tag, Tag) or end_tag.name == "a":
				if end_tag.parent is None:
					end_tag = None
					break
				end_tag = end_tag.parent
			if end_tag is not None:
				tmp_tag = end_tag.next_sibling
				while tmp_tag is not None:
					if not isinstance(tmp_tag, NavigableString) and tail_regex.search(tmp_tag.get_text().strip()):
						end_tag = tmp_tag
					tmp_tag = tmp_tag.next_sibling
		if start_tag is None or end_tag is None:
			raise TuguaError("No content found!\n  Start is '{}', end is '{}'.".format(start_tag, end_tag))
		return (start_tag, end_tag)

	def download(self, url, directory="", date=None, orig_url=None):
		if not date:
			date = datetime.date.today()
		if isinstance(date, datetime.date):
			date_str = date.strftime("%Y%m%d")
		else:
			date_str = str(date).strip()
		if not re.fullmatch(r"\d{8}", date_str):
			raise TuguaError("Invalid date '{}'.".format(date_str))
		directory = os.path.realpath(os.path.abspath(directory))
		src_dir = os.path.join(directory, self.config["TUGUA"]["SrcDir"])
		os.makedirs(src_dir, exist_ok=True)
		src_path = os.path.join(src_dir, date_str + ".html")
		url = (url or "").strip()
		self.base_url = url or None
		try:
			if url:
				if not self.down_url(url, src_path, referer="", hook=self._source_hook):
					raise TuguaError("Download article failed: {}".format(url))
			elif not os.path.isfile(src_path) or os.path.getsize(src_path) <= 0:
				raise TuguaError("No cached article found for {}.".format(date_str))
			with open(src_path, "rb") as src_file:
				data = src_file.read()
			src = self.parse_html(data)
			dest = BeautifulSoup("", self.config["TUGUA"]["HtmlParser"])
			title_tag_src = src.find("title")
			if title_tag_src is None:
				raise TuguaError("No title found!")
			title = _parse_title(title_tag_src.get_text(), date_str)
			head_regex = re.compile(self.config["SOURCECONF"]["HeadRegex"])
			tail_regex = re.compile(self.config["SOURCECONF"]["TailRegex"])
			epi_regex = re.compile(self.config["SOURCECONF"]["EpilogueRegex"])
			start_tag_src, end_tag_src = self._find_content_tags(src, head_regex, tail_regex)
			if not end_tag_src.next_element:
				src.append(dest.new_tag("end"))
			dest.append(dest.new_tag("html"))
			head_tag_dest = dest.new_tag("head")
			charset_tag = dest.new_tag("meta")
			charset_tag["http-equiv"] = "Content-Type"
			charset_tag["content"] = "text/html; charset={}".format(self.config["TUGUA"]["DestEncoding"])
			head_tag_dest.append(charset_tag)
			if self.config["STYLE"]["JqueryFile"]:
				head_tag_dest.append(dest.new_tag("script", type="text/javascript", src=self.config["STYLE"]["JqueryFile"]))
			if self.config["STYLE"]["CssFile"]:
				head_tag_dest.append(dest.new_tag("link", rel="stylesheet", type="text/css", href=self.config["STYLE"]["CssFile"]))
			if self.config["STYLE"]["JsFile"]:
				head_tag_dest.append(dest.new_tag("script", type="text/javascript", src=self.config["STYLE"]["JsFile"]))
			title_tag_dest = dest.new_tag("title")
			title_tag_dest.string = title
			head_tag_dest.append(title_tag_dest)
			dest.html.append(head_tag_dest)
			body_tag_dest = dest.new_tag("body")
			dest.html.append(body_tag_dest)

			def stop_func(tag):
				if tag == end_tag_src:
					return True
				if not tag or not tag.string:
					return False
				return bool(SUBTITLE_REGEX.match(tag.string.strip()))

			(prologue, curr_src) = self.analyze(start_tag_src, dest, stop_func=stop_func)
			sections = []
			while True:
				if curr_src is None:
					raise TuguaError("Unsupported Error!\n  Analysis tag suspended.")
				(section, curr_src) = self.analyze(curr_src, dest, stop_func=stop_func)
				sections.append(section)
				if curr_src == end_tag_src:
					(last_tag, _) = self.analyze(curr_src, dest, search_sibling=False)
					if last_tag.name == "div":
						last_tag.name = "p"
					section.append(last_tag)
					break

			number_error = 0
			number_delta = 0
			for index, section in enumerate(sections):
				number_count = index + 1
				subtitle = section
				while not isinstance(subtitle, NavigableString):
					subtitle = subtitle.next_element
					if subtitle is None:
						raise TuguaError("Content Error!\n  Expect section '{}' but no text found in '{}'.".format(number_count, section))
				subtitle_match = SUBTITLE_REGEX.match(subtitle)
				if not subtitle_match:
					raise TuguaError("Content Error!\n  Expect subtitle '【{}】' but actual is '{}'.".format(number_count, subtitle))
				curr_id = int(subtitle_match.group(1)) if subtitle_match.group(1) else number_count
				if curr_id != number_count and curr_id + number_delta != number_count:
					self.logger.warning("Subtitle number mismatch, expect '{}' but actual is '{}'.".format(number_count, subtitle_match.group(1)))
					number_error += 1
					number_delta = number_count - curr_id
				subtitle.replace_with(dest.new_string("【{:02}】{}".format(number_count, subtitle_match.group(2).strip())))
			if number_error > self.config["CORRECTION"].getint("TitleNumErrorMax"):
				raise TuguaError("Content Error!\n  Too many subtitle number mismatch, totally {} errors.".format(number_error))

			dest_dir = os.path.join(directory, date_str)
			os.makedirs(dest_dir, exist_ok=True)
			tmp_path = os.path.join(src_dir, self.config["TUGUA"]["TmpFile"])
			tmp_data = self._load_tmp(tmp_path)
			img_info = tmp_data.setdefault(date_str, {})
			if not isinstance(img_info, dict):
				img_info = {}
				tmp_data[date_str] = img_info
			for key in ("images", "faces"):
				if not isinstance(img_info.get(key), dict):
					img_info[key] = {}
			roots = [prologue] + sections
			pending = self._prepare_images(roots, dest_dir, img_info)
			temp_paths = [info["path"] for info in pending.values()]
			try:
				prologue = self.format(prologue, dest, img_dir=dest_dir, img_info=img_info, pending_images=pending)
				for index in range(len(sections)):
					counter = {"count": 0}
					section = self.format(sections[index], dest, img_dir=dest_dir, img_info=img_info, pending_images=pending, counter=counter, section_id="{:02}".format(index + 1), has_subtitle=True)
					for tmp_p in list(section.children):
						if isinstance(tmp_p, Tag) and re.match(self.config["SOURCECONF"]["RemoveParaRegex"], tmp_p.get_text().strip()):
							tmp_p.extract()
					sections[index] = section
			finally:
				self._save_tmp(tmp_path, tmp_data)
				for temp_path in temp_paths:
					try:
						os.remove(temp_path)
					except OSError:
						pass

			if not sections:
				raise TuguaError("Content Error!\n  No section found.")
			last_section = sections[-1]
			temp = []
			epi = None
			for child in last_section.children:
				contents = getattr(child, "contents", [])
				ch = contents[0] if contents else None
				if isinstance(ch, Tag) and ch.name in ("img", "embed"):
					temp.clear()
				elif isinstance(child, Tag) and epi_regex.search(child.get_text().strip()):
					epi = child
					break
				else:
					temp.append(child)
			if epi is None:
				raise TuguaError("Content Error!\n  No epilogue found in '{}'.".format(last_section))
			extra_tag = dest.new_tag("div")
			ad_tag = dest.new_tag("div")
			if temp:
				ad_tmp = temp[-1].extract()
				ad_contents = getattr(ad_tmp, "contents", [])
				ad_first = ad_contents[0] if ad_contents else None
				ad_string = getattr(ad_first, "string", None)
				if len(ad_contents) == 1 and isinstance(ad_first, Tag) and ad_first.name == "a" and isinstance(ad_string, str) and ad_string.startswith("http") and len(temp) > 1:
					ad_tag.append(temp[-2].extract())
					ad_tag.append(ad_tmp)
					temp = temp[:-2]
				else:
					ad_tag.append(ad_tmp)
					temp = temp[:-1]
				for item in temp:
					extra_tag.append(item.extract())
			epilogue_tag = dest.new_tag("div")
			while epi is not None:
				next_epi = epi.next_sibling
				epilogue_tag.append(epi.extract())
				epi = next_epi
			prologue["id"] = self.config["IDENT"]["Prologue"]
			prologue["class"] = self.config["IDENT"]["Prologue"]
			extra_tag["id"] = self.config["IDENT"]["Extra"]
			extra_tag["class"] = self.config["IDENT"]["Extra"]
			ad_tag["id"] = self.config["IDENT"]["Ad"]
			ad_tag["class"] = self.config["IDENT"]["Ad"]
			epilogue_tag["id"] = self.config["IDENT"]["Epilogue"]
			epilogue_tag["class"] = self.config["IDENT"]["Epilogue"]
			title_tag = dest.new_tag("div")
			title_tag["id"] = self.config["IDENT"]["Title"]
			title_tag["class"] = self.config["IDENT"]["Title"]
			title_tag.append(dest.new_tag("p"))
			title_tag.p.append(dest.new_tag("a"))
			title_tag.p.a["href"] = orig_url or url
			title_tag.p.a.string = title
			body_tag_dest.append(title_tag)
			body_tag_dest.append(prologue)
			for section in sections:
				body_tag_dest.append(section)
			body_tag_dest.append(extra_tag)
			body_tag_dest.append(ad_tag)
			body_tag_dest.append(epilogue_tag)
			dest_path = os.path.join(dest_dir, self.config["TUGUA"]["DestFile"])
			with open(dest_path, "wb") as dest_file:
				self.logger.info("Saving file '{}' ...".format(dest_path))
				dest_file.write(dest.prettify().encode(self.config["TUGUA"]["DestEncoding"]))
			tmp_data.pop(date_str, None)
			self._save_tmp(tmp_path, tmp_data)
		finally:
			self.base_url = None

	def _catalogue_json_items(self, data, url, catalog_path):
		items = []
		seen = set()
		payload = json.loads(data)
		base_url = self.config["TUGUA"]["TuguaURLPrefix"]
		current_url = url
		cursor = None
		for _ in range(MAX_CATALOG_PAGES):
			if not isinstance(payload, dict) or not isinstance(payload.get("hits"), list):
				break
			for hit in payload["hits"]:
				if not isinstance(hit, dict):
					continue
				href = (hit.get("source_url") or "").strip()
				title = (hit.get("topic") or "").strip()
				if not href:
					continue
				tugua_url = urllib.parse.urljoin(base_url, href)
				if tugua_url in seen:
					continue
				seen.add(tugua_url)
				items.append((title, tugua_url))
			if not payload.get("has_more"):
				break
			next_cursor = payload.get("next_cursor")
			if next_cursor is None or str(next_cursor) == str(cursor):
				break
			cursor = next_cursor
			current_url = self._set_query_param(current_url, "cursor", cursor)
			if not self.down_url(current_url, catalog_path, override=True):
				break
			with open(catalog_path, "rb") as catalog_file:
				data = catalog_file.read()
			try:
				payload = json.loads(data)
			except ValueError:
				break
		return items

	def _set_query_param(self, url, key, value):
		parts = urllib.parse.urlsplit(url)
		query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
		query[key] = [str(value)]
		return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query, doseq=True), parts.fragment))

	def _catalogue_items(self, data, url, catalog_path):
		try:
			payload = json.loads(data)
		except (UnicodeDecodeError, ValueError):
			payload = None
		if isinstance(payload, dict) and isinstance(payload.get("hits"), list):
			return self._catalogue_json_items(data, url, catalog_path)
		catalog = self.parse_html(data)
		items = []
		for item in catalog.find_all("a", href=True):
			title = item.get_text(strip=True)
			href = item["href"].strip()
			if href and CATALOG_TITLE_REGEX.match(title):
				items.append((title, urllib.parse.urljoin(url, href)))
		return items

	def catalogue(self, url, directory="", choice=None):
		directory = os.path.realpath(os.path.abspath(directory))
		os.makedirs(directory, exist_ok=True)
		if choice:
			src_path = os.path.join(directory, self.config["TUGUA"]["SrcDir"], choice + ".html")
			if os.path.isfile(src_path) and os.path.getsize(src_path) > 0:
				self.download("", directory=directory, date=choice)
				return 1
		catalog_path = os.path.join(directory, self.config["TUGUA"]["CatalogFile"])
		if not self.down_url(url, catalog_path, override=True):
			raise TuguaError("Download catalogue failed: {}".format(url))
		with open(catalog_path, "rb") as catalog_file:
			data = catalog_file.read()
		items = self._catalogue_items(data, url, catalog_path)
		min_date = self.config["TUGUA"]["MinDate"]
		count = 0
		for (tugua_title, tugua_url) in items:
			title_match = CATALOG_TITLE_REGEX.match(tugua_title)
			if not title_match:
				continue
			tugua_title = title_match.group(0).strip()
			tugua_date = title_match.group(1)
			if choice and choice != tugua_date:
				continue
			if min_date and min_date > tugua_date:
				continue
			tugua_dir = os.path.join(directory, tugua_date)
			tugua_index = os.path.join(tugua_dir, self.config["TUGUA"]["DestFile"])
			if os.path.isdir(tugua_dir) and os.path.isfile(tugua_index) and os.path.getsize(tugua_index) > 0:
				continue
			self.logger.info("Start Downloading tugua: {} ({}).".format(tugua_title, tugua_url))
			try:
				self.download(tugua_url, directory=directory, date=tugua_date)
				count += 1
			except Exception as err:
				self.logger.error("Skip tugua '{}': {}".format(tugua_title, str(err)), exc_info=True)
		return count


def _setup_logger(config, work_dir):
	logger = logging.getLogger("tugua")
	logger.handlers.clear()
	logger.propagate = False
	logger.setLevel(logging.DEBUG)
	formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
	stream_handler = logging.StreamHandler(sys.stdout)
	stream_handler.setFormatter(formatter)
	stream_handler.setLevel(logging.NOTSET)
	logger.addHandler(stream_handler)
	log_file = config["LOG"].get("LogFile", "")
	if log_file:
		if not os.path.isabs(log_file):
			log_file = os.path.join(work_dir, log_file)
		file_handler = logging.FileHandler(log_file, encoding="utf-8")
		file_handler.setFormatter(formatter)
		file_handler.setLevel(logging.NOTSET)
		logger.addHandler(file_handler)
	return logger


def main(argv):
	script_dir = get_py_path() or os.getcwd()
	config = ConfigParser()
	config_path = os.path.join(script_dir, "tugua.cfg")
	if not os.path.isfile(config_path):
		print("Config file not found: {}".format(config_path), file=sys.stderr)
		return 1
	config.read(config_path, encoding="UTF-8")
	raw_dir = config["TUGUA"]["TuguaDir"]
	work_dir = raw_dir if os.path.isabs(raw_dir) else os.path.join(script_dir, raw_dir)
	os.makedirs(work_dir, exist_ok=True)
	logger = _setup_logger(config, work_dir)
	proxy = config["NETWORK"].get("DownloadProxy", "")
	if proxy:
		os.environ["http_proxy"] = proxy
		os.environ["https_proxy"] = proxy
	if len(argv) > 4:
		logger.fatal("Usage: {} [date_string] [url_string] [orig_url_string]".format(argv[0]))
		return 1
	date = None
	url = None
	orig_url = None
	if len(argv) > 3:
		orig_url = argv[3]
		if orig_url.isdigit():
			orig_url = config["TUGUA"]["TuguaURLPrefix"] + orig_url
	if len(argv) > 2:
		url = argv[2]
	if len(argv) > 1:
		date = argv[1]
	converter = TuguaConverter(config, logger)
	try:
		if date and url:
			converter.download(url, directory=work_dir, date=date, orig_url=orig_url)
			count = 1
		else:
			count = converter.catalogue(config["TUGUA"]["CatalogURL"], directory=work_dir, choice=date)
		logger.info("Totally {} tugua downloaded.".format(count))
	except KeyboardInterrupt:
		logger.warning("Interrupted by user.")
		return 130
	except Exception:
		logger.critical("!!! Exception occurred !!!", exc_info=True)
		return 1
	finally:
		logger.info("--------------------------------")
	return 0


if __name__ == "__main__":
	sys.exit(main(sys.argv))
