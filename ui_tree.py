"""Project accessibility nodes into meaningful regions and executable choices."""

from __future__ import annotations

from dataclasses import dataclass, field


REGIONS = {
    "AXMenuBar": "Menu bar",
    "AXToolbar": "Toolbar",
    "AXSourceList": "Sidebar",
    "AXSidebar": "Sidebar",
    "AXOutline": "Outline",
    "AXBrowser": "Column browser",
    "AXColumn": "Column",
    "AXScrollArea": "Content",
    "AXWebArea": "Web content",
    "AXList": "List",
    "AXTable": "Table",
    "AXGrid": "Grid",
    "AXTabGroup": "Tabs",
    "AXRadioGroup": "Options",
    "AXNavigationBar": "Navigation",
}
DIALOGS = {"AXSheet", "AXDialog", "AXSystemDialog", "AXPopover"}
ITEMS = {"AXRow", "AXCell", "AXListItem", "AXOutlineRow", "AXIcon"}
ROLES = {
    "AXButton": "button",
    "AXCheckBox": "checkbox",
    "AXRadioButton": "radio button",
    "AXLink": "link",
    "AXPopUpButton": "pop-up button",
    "AXMenuButton": "menu button",
    "AXMenuBarItem": "menu",
    "AXMenuItem": "menu item",
    "AXDisclosureTriangle": "disclosure triangle",
    "AXTab": "tab",
    "AXSwitch": "switch",
    "AXRow": "row",
    "AXCell": "cell",
    "AXListItem": "list item",
    "AXOutlineRow": "outline row",
    "AXIcon": "icon",
}


@dataclass
class Node:
    role: str
    title: str = ""
    subrole: str = ""
    element: object = None
    states: tuple[str, ...] = ()
    action: str = ""
    children: list[Node] = field(default_factory=list)
    location: str = ""


@dataclass
class Control:
    element: object
    title: str
    role: str
    states: tuple[str, ...]
    context: str = ""
    path: tuple[str, ...] = ()
    action: str = "AXPress"

    @property
    def label(self):
        details = ", ".join((ROLES.get(self.role, self.role.removeprefix("AX")), *self.states))
        suffix = f" [{self.context}]" if self.context else ""
        return f"{self.title[:80]} ({details}){suffix}"

    def caption(self, app_name):
        title = self.title[:80]
        if self.role == "AXMenuBarItem" and self.title.casefold() == app_name.casefold():
            title = "Application menu"
        details = [s for s in self.states if s not in ("unselected", "collapsed")]
        if self.role == "AXDisclosureTriangle" and "collapsed" in self.states:
            details.append("collapsed")
        if self.context:
            details.append(self.context)
        return f"{title} [{', '.join(details)}]" if details else title

    @property
    def current_tab(self):
        return self.role in ("AXRadioButton", "AXTab") and "selected" in self.states

    @property
    def verb(self):
        if self.action == "AXShowMenu" or self.role in ("AXMenuBarItem", "AXMenuButton", "AXPopUpButton"):
            return "open menu"
        if self.action in ("AXPick", "AXSelected") or self.role in ("AXTab", "AXRadioButton"):
            return "select"
        if self.role in ("AXCheckBox", "AXSwitch"):
            return "uncheck" if "checked" in self.states else "check"
        if self.role == "AXDisclosureTriangle":
            return "collapse" if "expanded" in self.states else "expand"
        return "click"


@dataclass
class Screen:
    scope: str
    controls: list[Control]
    modal: bool = False
    selection: tuple[str, ...] = ()
    locations: tuple[str, ...] = ()

    def evidence(self, app_name):
        """Observable results, not the controls that could produce them."""
        facts = {}
        kind, _, title = self.scope.partition(": ")
        if title:
            if kind == "Menu" and title.casefold() == app_name.casefold():
                title = "Application menu"
            facts[kind.lower()] = title
        if self.locations:
            facts["location"] = self.locations
        if self.selection:
            facts["selected"] = self.selection
        for control in self.controls:
            for state in control.states:
                if state in ("checked", "unchecked", "mixed", "expanded") or (
                    state == "collapsed" and control.role == "AXDisclosureTriangle"
                ):
                    facts.setdefault(state, []).append(control.title[:80])
        return facts


def outcome(before, after):
    """Report new facts only. A disappearing button is not evidence of success."""
    result = {}
    for key, value in after.items():
        if isinstance(value, str):
            if value != before.get(key):
                result[key] = value
        else:
            added = [v for v in value if v not in before.get(key, ())]
            if added:
                result[key] = added[:8]
    return result


def active_scope(root):
    """An open menu or dialog owns the interaction, not its opener or background."""
    scope = (0, 0, "Window", root)

    def visit(node, parent, depth):
        nonlocal scope
        if node.role == "AXMenu":
            candidate = (4, depth, f"Menu: {node.title or parent.title or 'open menu'}", node)
        elif any(child.role == "AXMenuItem" for child in node.children):
            items = [child for child in node.children if child.role == "AXMenuItem"]
            candidate = (4, depth, f"Menu: {node.title or 'open menu'}", Node("AXMenu", children=items))
        elif node.role in DIALOGS or node.subrole in DIALOGS:
            candidate = (3, depth, f"Dialog: {node.title or 'active dialog'}", node)
        elif node.role == "AXMenuBarItem" and "selected" in node.states:
            # Don't propose clicking the opener again while its menu is loading.
            candidate = (2, depth, f"Menu: {node.title}", Node("AXMenu", children=node.children))
        elif node.role == "AXWindow" and node.title:
            candidate = (1, depth, f"Window: {node.title}", root)
        else:
            candidate = None
        if candidate and candidate[:2] > scope[:2]:
            scope = candidate
        for child in node.children:
            visit(child, node, depth + 1)

    visit(root, root, 0)
    priority, _, name, node = scope
    return name[:100], node, priority >= 2


def semantic_screen(root):
    scope, active, modal = active_scope(root)
    controls = []
    selection = set()
    locations = set()

    def visit(node, path):
        if node.location:
            locations.add(node.location)
        region = REGIONS.get(node.subrole) or REGIONS.get(node.role)
        if region:
            name = f"{region}: {node.title[:48]}" if node.title else region
        elif node.role == "AXGroup" and node.title and not node.action:
            name = node.title[:48]
        else:
            name = None
        if name and name not in path:
            path = (*path, name)
        if node.title and "selected" in node.states and (
            node.role in ITEMS or node.role in ("AXRadioButton", "AXTab", "AXButton")
        ):
            selection.add(node.title[:80])
        if node.action and node.title:
            controls.append(Control(
                node.element, node.title, node.role, node.states,
                path=path if path or modal else ("Content",), action=node.action,
            ))
        for child in node.children:
            visit(child, path)

    visit(active, ())
    return Screen(scope, controls, modal, tuple(sorted(selection)[:8]), tuple(sorted(locations)[:3]))


@dataclass
class Region:
    name: str
    children: dict[str, Region] = field(default_factory=dict)
    actions: list[tuple[str, Control]] = field(default_factory=list)

    def groups(self, path=()):
        """Each control belongs to exactly one region, including controls on parent nodes."""
        if self.actions:
            yield path, self.actions
        for child in self.children.values():
            yield from child.groups((*path, child.name))


def action_tree(choices):
    """Build only branches containing eligible actions, preserving their native targets."""
    root = Region("Visible controls")
    for label, control in choices:
        branch = root
        for name in control.path:
            branch = branch.children.setdefault(name, Region(name))
        branch.actions.append((label, control))
    return root
