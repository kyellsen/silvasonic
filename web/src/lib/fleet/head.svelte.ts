// Reactive title slot fed by the active Console detail page so the layout's
// phone head can show the station's name once loaded (web_interface_shell.md §10).

class ConsoleHead {
  detailTitle = $state<string | null>(null);
}

export const consoleHead = new ConsoleHead();
