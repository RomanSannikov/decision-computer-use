"""Read live macOS choices and act on the specific selected native object."""

import time
from collections import Counter, deque
from urllib.parse import unquote, urlsplit

import ApplicationServices as ax
from AppKit import NSApplicationActivationPolicyRegular, NSRunningApplication, NSWorkspace
from CoreFoundation import CFEqual
from Foundation import NSDate, NSRunLoop

from ui_tree import DIALOGS, ITEMS, REGIONS, ROLES, Node, semantic_screen


MENU_HOSTS = {"AXMenuBarItem", "AXMenuButton", "AXPopUpButton", "AXMenuItem"}
MAX_NODES = 500


class ActionStopped(RuntimeError):
    """An app or target is no longer safe to act on for this goal."""


def wait_for_ui(seconds):
    # AppKit caches running-app state until the main run loop advances.
    NSRunLoop.mainRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(seconds))


def label(value):
    text = "".join(c if c.isprintable() else " " for c in str(value))
    return " ".join(text.split())


def apps():
    wait_for_ui(0.01)
    running = [
        (label(app.localizedName()), app)
        for app in NSWorkspace.sharedWorkspace().runningApplications()
        if app.activationPolicy() == NSApplicationActivationPolicyRegular
        and not app.isTerminated()
        and app.processIdentifier() > 0
        and app.localizedName()
    ]
    return sorted(running, key=lambda item: item[0].casefold())


def check_app(app):
    if not ax.AXIsProcessTrusted():
        raise RuntimeError(
            "Allow your terminal in System Settings > Privacy & Security > "
            "Device Control and Data Access (Accessibility on older macOS versions)."
        )
    current = NSRunningApplication.runningApplicationWithProcessIdentifier_(app.processIdentifier())
    if not current or app.isTerminated() or not app.isEqual_(current):
        raise ActionStopped("The selected app is no longer running.")


def check_frontmost(app, *, activating=False):
    deadline = time.monotonic() + (2.0 if activating else 0)
    while True:
        wait_for_ui(0.05 if activating else 0.01)
        current = NSWorkspace.sharedWorkspace().frontmostApplication()
        if current and app.isEqual_(current):
            return
        if time.monotonic() >= deadline:
            break
    foreground = label(current.localizedName()) if current else "unknown"
    reason = "did not become frontmost" if activating else "lost focus"
    raise ActionStopped(f"{label(app.localizedName())} {reason}. Frontmost: {foreground}. No action sent.")


def activate(name, app, *, require_frontmost=False):
    check_app(app)
    if label(app.localizedName()) != name or not app.activateWithOptions_(0):
        raise ActionStopped("The selected app changed or macOS refused activation.")
    if require_frontmost:
        check_frontmost(app, activating=True)


def attribute(element, key):
    error, value = ax.AXUIElementCopyAttributeValue(element, key, None)
    return value if error == ax.kAXErrorSuccess else None


def control_states(node, role):
    selected = attribute(node, ax.kAXSelectedAttribute)
    expanded = attribute(node, ax.kAXExpandedAttribute)
    checked = None

    # Some controls expose their state only as a numeric AXValue.
    if role in ("AXRadioButton", "AXTab") and selected is None:
        selected = attribute(node, ax.kAXValueAttribute)
    if role in ("AXCheckBox", "AXSwitch"):
        checked = attribute(node, ax.kAXValueAttribute)
    elif role == "AXMenuItem":
        mark = attribute(node, ax.kAXMenuItemMarkCharAttribute)
        if mark is not None:
            checked = bool(mark)
    elif role == "AXDisclosureTriangle" and expanded is None:
        expanded = attribute(node, ax.kAXDisclosingAttribute)
        if expanded is None:
            expanded = attribute(node, ax.kAXValueAttribute)

    for value, on, off in (
        (selected, "selected", "unselected"),
        (checked, "checked", "unchecked"),
        (expanded, "expanded", "collapsed"),
    ):
        if value in (1, "1"):
            yield on
        elif value in (0, "0"):
            yield off
    if checked in (2, -1, "2", "-1"):
        yield "mixed"


def native_action(node):
    enabled = attribute(node.element, ax.kAXEnabledAttribute)
    if enabled is not None and not enabled:
        return ""
    error, actions = ax.AXUIElementCopyActionNames(node.element, None)
    if error == ax.kAXErrorSuccess and actions:
        for action in (ax.kAXPressAction, ax.kAXPickAction):
            if action in actions:
                return action
        if node.role in MENU_HOSTS and ax.kAXShowMenuAction in actions:
            return ax.kAXShowMenuAction
    if node.role in ITEMS and "unselected" in node.states:
        error, writable = ax.AXUIElementIsAttributeSettable(node.element, ax.kAXSelectedAttribute, None)
        if error == ax.kAXErrorSuccess and writable:
            return ax.kAXSelectedAttribute
    return ""


def location(value, *, document=False):
    # Only the host and path are relevant. Exclude credentials, queries and fragments.
    try:
        parts = urlsplit(str(value or ""))
        if parts.scheme in ("http", "https") and parts.hostname:
            return label(parts.hostname + parts.path)[:160]
        if document and parts.scheme in ("", "file") and parts.netloc in ("", "localhost"):
            if parts.path.startswith("/"):
                return label(unquote(parts.path))[:160]
    except ValueError:
        pass
    return ""


def duplicate_context(control):
    if control.role == "AXLink":
        url = location(attribute(control.element, ax.kAXURLAttribute))
        if url:
            return url[:80]
    parent = attribute(control.element, ax.kAXParentAttribute)
    if parent:
        title = attribute(parent, ax.kAXTitleAttribute) or attribute(parent, ax.kAXDescriptionAttribute)
        if title:
            return f"in {label(title)[:60]}"
    return ""


def focused_window(root):
    return attribute(root, ax.kAXFocusedWindowAttribute) or attribute(root, ax.kAXMainWindowAttribute)


def children(node):
    element = node.element
    # A menu bar can report its active heading as both selected and collapsed.
    active_heading = node.role == "AXMenuBarItem" and "selected" in node.states
    if node.role in MENU_HOSTS:
        shown = attribute(element, ax.kAXShownMenuUIElementAttribute)
        if shown and attribute(shown, ax.kAXRoleAttribute) == "AXMenu":
            return [shown]
        # Menu bar entries may expose their whole menu even while closed.
        inactive_entry = (
            node.role in ("AXMenuBarItem", "AXMenuItem")
            and "expanded" not in node.states and "selected" not in node.states
        )
        if not active_heading and ("collapsed" in node.states or inactive_entry):
            return []
    visible = attribute(element, ax.kAXVisibleChildrenAttribute)
    if visible is None or (active_heading and not visible):
        visible = attribute(element, ax.kAXChildrenAttribute)
    if not visible and node.role in ("AXTable", "AXOutline", "AXColumn", "AXList"):
        visible = attribute(element, ax.kAXVisibleRowsAttribute)
    return visible or []


def physical_tree(app):
    check_app(app)
    native = ax.AXUIElementCreateApplication(app.processIdentifier())
    root = Node("AXApplication", element=native)
    window = focused_window(native)
    bar = attribute(native, ax.kAXMenuBarAttribute)
    menu = attribute(native, ax.kAXShownMenuUIElementAttribute)
    if menu and attribute(menu, ax.kAXRoleAttribute) != "AXMenu":
        menu = None
    if not menu:
        focused = attribute(native, ax.kAXFocusedUIElementAttribute)
        if focused:
            role = attribute(focused, ax.kAXRoleAttribute)
            if role == "AXMenu":
                menu = focused
            elif role == "AXMenuItem":
                menu = attribute(focused, ax.kAXParentAttribute)
    if window and attribute(window, ax.kAXMinimizedAttribute):
        window = None

    pending = deque((root, item) for item in (menu, window, bar) if item)
    visited = set()
    nodes = []
    while pending and len(visited) < MAX_NODES:
        parent, element = pending.popleft()
        if id(element) in visited:
            continue
        visited.add(id(element))
        if attribute(element, ax.kAXHiddenAttribute):
            continue
        role = attribute(element, ax.kAXRoleAttribute) or ""
        if role in ("AXTextArea", "AXTextField", "AXSecureTextField"):
            continue
        title = attribute(element, ax.kAXTitleAttribute) or attribute(element, ax.kAXDescriptionAttribute)
        if not title and role == "AXStaticText" and parent.role in ITEMS and not parent.title:
            title = attribute(element, ax.kAXValueAttribute)
        node = Node(role, label(title or ""), attribute(element, ax.kAXSubroleAttribute) or "", element)
        if role in ("AXWindow", "AXWebArea"):
            for key in (ax.kAXDocumentAttribute, ax.kAXURLAttribute):
                node.location = location(attribute(element, key), document=True)
                if node.location:
                    break
        if role in ROLES or (
            node.title and role not in REGIONS and role not in DIALOGS
            and role not in ("AXWindow", "AXMenu", "AXStaticText")
        ):
            node.states = tuple(control_states(element, role))
            node.action = native_action(node)
        parent.children.append(node)
        nodes.append(node)
        remaining = MAX_NODES - len(visited) - len(pending)
        if remaining > 0:
            pending.extend((node, child) for child in children(node)[:remaining])

    # Unnamed rows often put their visible label on a child cell or static text.
    for node in reversed(nodes):
        if node.role in ITEMS and not node.title:
            node.title = next((c.title for c in node.children
                               if c.title and c.role in ("AXCell", "AXStaticText")), "")
    return root


def observe(app):
    screen = semantic_screen(physical_tree(app))
    counts = Counter(c.label for c in screen.controls)
    for control in screen.controls:
        if counts[control.label] > 1:
            control.context = duplicate_context(control)
    return screen


def perform(app, control, scope, *, require_frontmost=False):
    # Revalidate the native element, its region and the specific operation.
    view = observe(app)
    if view.scope != scope:
        raise ActionStopped(f"Scope changed from {scope!r} to {view.scope!r}. No action sent.")
    if not any(
        current.path == control.path and current.action == control.action
        and current.label == control.label and CFEqual(current.element, control.element)
        for current in view.controls
    ):
        raise ActionStopped("The selected control changed or disappeared. No action sent.")
    if require_frontmost:
        check_frontmost(app)
    if control.action == ax.kAXSelectedAttribute:
        error = ax.AXUIElementSetAttributeValue(control.element, ax.kAXSelectedAttribute, True)
    else:
        error = ax.AXUIElementPerformAction(control.element, control.action)
    if error != ax.kAXErrorSuccess:
        raise ActionStopped(f"macOS returned AX error {error}. Check the app; not retrying.")
