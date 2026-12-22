# -*- coding: utf-8 -*-
# Glance Exclude: drop failed parts from a running print. The bed map draws
# every object Klipper knows about (exclude_object, filled in by Moonraker's
# object processing) with a number badge; the list on the right repeats the
# numbers with names and state. Tap a part on either to select it, then the
# red Exclude verb asks for confirmation and sends EXCLUDE_OBJECT.
#
# Colors follow the job screen: green = still printing, bright green fill =
# the part the nozzle is on right now, cyan = selected, grey with a red
# cross = excluded. The rail keeps showing print progress.

import logging
import re

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango
from ks_includes.screen_panel import ScreenPanel
from panels.glance_metrics import px

GREEN = (0.25, 0.85, 0.41)
CYAN = (0.2, 0.77, 0.91)
RED = (0.9, 0.28, 0.3)
GREY = (0.48, 0.49, 0.53)
# slicer suffixes Moonraker leaves in object names ("PART_STL_2")
NAME_RE = re.compile(r"^(.*?)(?:[_ ](?:STL|OBJ|3MF|STEP|AMF))?(?:[_ ](\d+))?$", re.I)


def pretty_name(name):
    m = NAME_RE.match(name)
    base, idx = (m.group(1), m.group(2)) if m else (name, None)
    base = base.replace("_", " ").strip() or name
    if base.isupper():
        base = base.capitalize()
    return f"{base} #{idx}" if idx else base


def point_in_polygon(x, y, poly):
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i][0], poly[i][1]
        xj, yj = poly[j][0], poly[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-9) + xi:
            inside = not inside
        j = i
    return inside


def polygon_area(poly):
    return abs(sum(poly[i - 1][0] * p[1] - p[0] * poly[i - 1][1]
                   for i, p in enumerate(poly))) / 2


class Panel(ScreenPanel):
    def __init__(self, screen, title, **kwargs):
        title = title or _("Exclude Object")
        super().__init__(screen, title)
        self.objects = []
        self.excluded = []
        self.current = None
        self.selected = None
        self.rows = {}
        self.names_sig = None
        self.view = (0.0, 0.0, 300.0)  # x0, y0, span (bed mm) shown by the map

        stepper_x = self._printer.get_config_section("stepper_x") or {}
        stepper_y = self._printer.get_config_section("stepper_y") or {}
        try:
            max_x = float(stepper_x.get("position_max", 300))
            max_y = float(stepper_y.get("position_max", 300))
        except (TypeError, ValueError):
            max_x = max_y = 300.0
        # the map represents the plate, not the full travel (see glance_move)
        self.bed_x = min(max_x, 300.0)
        self.bed_y = min(max_y, 300.0)
        self.view = (0.0, 0.0, max(self.bed_x, self.bed_y))

        # ---- left: bed map ----
        self.map = Gtk.DrawingArea()
        self.map.set_size_request(px(screen, 422), px(screen, 422))
        self.map.add_events(Gdk.EventMask.BUTTON_RELEASE_MASK
                            | Gdk.EventMask.BUTTON_PRESS_MASK)
        self.map.connect("draw", self.on_draw)
        self.map.connect("button-release-event", self.on_map_release)
        map_wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        map_wrap.set_valign(Gtk.Align.CENTER)
        map_wrap.pack_start(self.map, False, False, 0)

        # ---- right: title, object list, verb ----
        phase = Gtk.Label(label=_("EXCLUDE OBJECT"), xalign=0)
        phase.get_style_context().add_class("glance-phase")
        self.count_lbl = Gtk.Label(label="", xalign=0)
        self.count_lbl.get_style_context().add_class("glance-subline")

        self.list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        scroll = self._gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.add(self.list_box)

        self.hint_lbl = Gtk.Label(label="", xalign=0)
        self.hint_lbl.get_style_context().add_class("glance-fname")
        self.hint_lbl.set_ellipsize(Pango.EllipsizeMode.END)

        self.btn_exclude = Gtk.Button(label=_("Exclude"))
        self.btn_exclude.get_style_context().add_class("glance-action")
        self.btn_exclude.get_style_context().add_class("glance-exclude-btn")
        self.btn_exclude.connect("clicked", self.confirm_exclude)
        if lbl := self.btn_exclude.get_child():
            lbl.set_ellipsize(Pango.EllipsizeMode.END)

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, hexpand=True)
        side.get_style_context().add_class("glance-exclude-side")
        side.pack_start(phase, False, False, 0)
        side.pack_start(self.count_lbl, False, False, 0)
        side.pack_start(scroll, True, True, 0)
        side.pack_start(self.hint_lbl, False, False, 0)
        side.pack_end(self.btn_exclude, False, False, 0)

        main = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, hexpand=True,
                       vexpand=True, spacing=16)
        main.get_style_context().add_class("glance-move-main")
        main.pack_start(map_wrap, False, False, 0)
        main.pack_start(side, True, True, 0)

        self.rail = Gtk.ProgressBar(hexpand=True)
        self.rail.get_style_context().add_class("glance-rail")
        self.rail.set_size_request(-1, px(screen, 32))

        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.root.get_style_context().add_class("glance-root")
        self.root.pack_start(main, True, True, 0)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        inner.pack_start(self.root, True, True, 0)
        inner.pack_end(self.rail, False, False, 0)
        self.content.pack_start(inner, True, True, 0)
        for w in (self.root, self.rail):
            w.get_style_context().add_class("ph-print")

        self._sync()

    # ---- state --------------------------------------------------------------

    def _sync(self):
        gs = self._printer.get_stat
        objects = gs("exclude_object", "objects") or []
        self.objects = objects if isinstance(objects, list) else []
        excluded = gs("exclude_object", "excluded_objects") or []
        self.excluded = excluded if isinstance(excluded, list) else []
        cur = gs("exclude_object", "current_object")
        self.current = cur if isinstance(cur, str) else None
        names = tuple(o["name"] for o in self.objects)
        if names != self.names_sig:
            self.names_sig = names
            if self.selected not in names:
                self.selected = None
            self._build_rows()
            self.view = self._fit_view()
        if self.selected in self.excluded:
            self.selected = None
        progress = gs("virtual_sdcard", "progress")
        if isinstance(progress, (int, float)):
            self.rail.set_fraction(min(max(progress, 0), 1))
        self._refresh()

    def _remaining(self):
        return [o["name"] for o in self.objects if o["name"] not in self.excluded]

    def _build_rows(self):
        for child in self.list_box.get_children():
            self.list_box.remove(child)
        self.rows = {}
        for i, obj in enumerate(self.objects):
            name = obj["name"]
            btn = Gtk.Button()
            btn.get_style_context().add_class("glance-exclude-row")
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            num = Gtk.Label(label=str(i + 1))
            num.get_style_context().add_class("glance-exclude-num")
            num.set_size_request(px(self._screen, 36), -1)
            nm = Gtk.Label(label=pretty_name(name), xalign=0, hexpand=True)
            nm.get_style_context().add_class("glance-exclude-name")
            nm.set_ellipsize(Pango.EllipsizeMode.END)
            # state goes under the name, not beside it: on the real screen
            # width a side-by-side state label truncated the names
            st = Gtk.Label(label="", xalign=0)
            st.get_style_context().add_class("glance-exclude-state")
            st.set_no_show_all(True)
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True,
                           valign=Gtk.Align.CENTER)
            text.pack_start(nm, False, False, 0)
            text.pack_start(st, False, False, 0)
            box.pack_start(num, False, False, 0)
            box.pack_start(text, True, True, 0)
            btn.add(box)
            btn.connect("clicked", self.select, name)
            self.list_box.pack_start(btn, False, False, 0)
            self.rows[name] = (btn, st)
        self.list_box.show_all()

    def _refresh(self):
        remaining = self._remaining()
        total = len(self.objects)
        if total:
            self.count_lbl.set_label(
                f"{len(remaining)} " + _("of") + f" {total} " + _("objects printing"))
        else:
            self.count_lbl.set_label(_("No objects in this print"))
        for name, (btn, st) in self.rows.items():
            ctx = btn.get_style_context()
            excluded = name in self.excluded
            for cls in ("glance-exclude-sel", "glance-exclude-off", "glance-exclude-now"):
                ctx.remove_class(cls)
            if excluded:
                ctx.add_class("glance-exclude-off")
                st.set_label(_("excluded"))
            elif name == self.current:
                ctx.add_class("glance-exclude-now")
                st.set_label(_("printing now"))
            else:
                st.set_label("")
            st.set_visible(bool(st.get_label()))
            if name == self.selected:
                ctx.add_class("glance-exclude-sel")
            btn.set_sensitive(not excluded)

        if total == 0:
            self.hint_lbl.set_label(_("Enable object processing in Moonraker to use this"))
            self.btn_exclude.set_label(_("Exclude"))
            self.btn_exclude.set_sensitive(False)
        elif self.selected is None:
            self.hint_lbl.set_label(_("Tap a part on the map or in the list"))
            self.btn_exclude.set_label(_("Exclude"))
            self.btn_exclude.set_sensitive(False)
        elif remaining == [self.selected]:
            # excluding the last part leaves a print that only moves air
            self.hint_lbl.set_label(_("Last part left - cancel the print instead"))
            self.btn_exclude.set_label(_("Exclude") + f" #{self._number(self.selected)}")
            self.btn_exclude.set_sensitive(False)
        else:
            self.hint_lbl.set_label(pretty_name(self.selected))
            self.btn_exclude.set_label(_("Exclude") + f" #{self._number(self.selected)}")
            self.btn_exclude.set_sensitive(True)
        self.map.queue_draw()

    def _number(self, name):
        for i, o in enumerate(self.objects):
            if o["name"] == name:
                return i + 1
        return "?"

    # ---- drawing ------------------------------------------------------------

    def _fit_view(self):
        # zoom to the parts: a plate of small parts is a cluster of specks at
        # full-bed scale, too small to tap. Square view around the parts'
        # extents with a margin, at least 90mm across, kept on the plate.
        full = max(self.bed_x, self.bed_y)
        pts = [p for o in self.objects for p in (o.get("polygon") or [])]
        pts += [o["center"] for o in self.objects if o.get("center")]
        if not pts:
            return (0.0, 0.0, full)
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        span = max(max(xs) - min(xs), max(ys) - min(ys)) * 1.3 + 20
        span = min(max(span, 90.0), full)
        cx = (min(xs) + max(xs)) / 2
        cy = (min(ys) + max(ys)) / 2
        x0 = min(max(cx - span / 2, 0.0), full - span)
        y0 = min(max(cy - span / 2, 0.0), full - span)
        return (x0, y0, span)

    def _to_px(self, bx, by, w, h):
        x0, y0, span = self.view
        return (bx - x0) / span * w, h - (by - y0) / span * h

    def _to_bed(self, x, y, w, h):
        x0, y0, span = self.view
        return x0 + x / w * span, y0 + (1 - y / h) * span

    def on_draw(self, da, cr):
        w = da.get_allocated_width()
        h = da.get_allocated_height()
        cr.set_source_rgb(0.063, 0.078, 0.106)
        cr.rectangle(0, 0, w, h)
        cr.fill()
        # grid on bed coordinates: 50mm lines (10mm when zoomed in close),
        # so the spacing tells the zoom level
        x0, y0, span = self.view
        step = 50 if span > 120 else 10
        cr.set_line_width(1)
        cr.set_source_rgba(1, 1, 1, 0.07)
        g = (int(x0 // step) + 1) * step
        while g < x0 + span:
            x, _y = self._to_px(g, 0, w, h)
            cr.move_to(x, 0)
            cr.line_to(x, h)
            g += step
        g = (int(y0 // step) + 1) * step
        while g < y0 + span:
            _x, y = self._to_px(0, g, w, h)
            cr.move_to(0, y)
            cr.line_to(w, y)
            g += step
        cr.stroke()
        cr.set_source_rgba(0.23, 0.26, 0.33, 1)
        cr.rectangle(0.5, 0.5, w - 1, h - 1)
        cr.stroke()
        if span < max(self.bed_x, self.bed_y):
            cr.select_font_face("Space Grotesk")
            cr.set_font_size(16)
            cr.set_source_rgba(0.48, 0.49, 0.53, 1)
            cr.move_to(8, h - 8)
            cr.show_text(f"{span:.0f} mm  ·  " + _("grid") + f" {step} mm")

        cr.select_font_face("Space Grotesk")
        for i, obj in enumerate(self.objects):
            name = obj["name"]
            poly = obj.get("polygon") or []
            excluded = name in self.excluded
            selected = name == self.selected
            color = GREY if excluded else (CYAN if selected else GREEN)
            if poly:
                pts = [self._to_px(p[0], p[1], w, h) for p in poly]
                cr.move_to(*pts[0])
                for p in pts[1:]:
                    cr.line_to(*p)
                cr.close_path()
                fill = 0.18 if excluded else (0.85 if name == self.current and not selected
                                              else 0.35 if selected else 0.22)
                cr.set_source_rgba(*color, fill)
                cr.fill_preserve()
                cr.set_source_rgba(*color, 1)
                cr.set_line_width(4 if selected else 2)
                cr.stroke()
                if excluded:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    cr.set_source_rgba(*RED, 0.9)
                    cr.set_line_width(3)
                    cr.move_to(min(xs), min(ys))
                    cr.line_to(max(xs), max(ys))
                    cr.move_to(max(xs), min(ys))
                    cr.line_to(min(xs), max(ys))
                    cr.stroke()
            center = obj.get("center")
            if not center and poly:
                center = (sum(p[0] for p in poly) / len(poly), sum(p[1] for p in poly) / len(poly))
            if center:
                cx, cy = self._to_px(center[0], center[1], w, h)
                # number badge: dark disc so it reads on any fill
                cr.set_source_rgba(0.04, 0.05, 0.06, 0.85)
                cr.arc(cx, cy, 15, 0, 6.284)
                cr.fill()
                cr.set_source_rgba(*color, 1)
                cr.set_font_size(20)
                label = str(i + 1)
                ext = cr.text_extents(label)
                cr.move_to(cx - ext.width / 2 - ext.x_bearing, cy - ext.height / 2 - ext.y_bearing)
                cr.show_text(label)
        return False

    # ---- interaction --------------------------------------------------------

    def on_map_release(self, da, event):
        w = da.get_allocated_width()
        h = da.get_allocated_height()
        bx, by = self._to_bed(event.x, event.y, w, h)
        hits = [o for o in self.objects
                if o.get("polygon") and point_in_polygon(bx, by, o["polygon"])]
        if hits:
            # overlapping footprints: the smallest one is the likely target
            hit = min(hits, key=lambda o: polygon_area(o["polygon"]))
        else:
            # small parts: accept a tap near the number badge
            hit, best = None, (24 / w * self.view[2]) ** 2
            for o in self.objects:
                c = o.get("center")
                if c:
                    d = (c[0] - bx) ** 2 + (c[1] - by) ** 2
                    if d < best:
                        hit, best = o, d
        if hit is None:
            self.selected = None
        elif hit["name"] not in self.excluded:
            self.selected = hit["name"]
        self._refresh()
        return True

    def select(self, widget, name):
        self.selected = None if self.selected == name else name
        self._refresh()

    def confirm_exclude(self, widget):
        if self.selected is None:
            return
        buttons = [
            {"name": _("Exclude"), "response": Gtk.ResponseType.OK, "style": "dialog-error"},
            {"name": _("Go Back"), "response": Gtk.ResponseType.CANCEL, "style": "dialog-info"},
        ]
        label = Gtk.Label(hexpand=True, vexpand=True, wrap=True)
        label.set_markup(
            _("Stop printing this part for the rest of the job?") + "\n\n<b>"
            + f"#{self._number(self.selected)}  "
            + GLib.markup_escape_text(pretty_name(self.selected)) + "</b>")
        self._gtk.Dialog(_("Exclude Object"), buttons, label, self.do_exclude, self.selected)

    def do_exclude(self, dialog, response_id, name):
        self._gtk.remove_dialog(dialog)
        if response_id != Gtk.ResponseType.OK:
            return
        logging.info(f"glance_exclude: excluding {name}")
        # names come from the gcode's EXCLUDE_OBJECT_DEFINE, so they're safe
        # as a bare parameter (no spaces); exclude_object upper-cases anyway
        self._screen._ws.klippy.gcode_script(f"EXCLUDE_OBJECT NAME={name}")
        self.selected = None
        self._refresh()

    # ---- panel lifecycle ----------------------------------------------------

    def activate(self):
        self._sync()

    def process_update(self, action, data):
        if action != "notify_status_update":
            return
        if "print_stats" in data and "state" in data["print_stats"]:
            if data["print_stats"]["state"] not in ("printing", "paused"):
                # job over: nothing left to exclude, back to the job screen
                self._screen._menu_go_back()
                return
        if "exclude_object" in data or "virtual_sdcard" in data:
            self._sync()

