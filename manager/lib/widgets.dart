import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';

import 'api.dart';
import 'store.dart';

/// Gives every screen the connected phone's API client.
class AppScope extends InheritedWidget {
  const AppScope({
    super.key,
    required this.api,
    required this.server,
    required this.onDisconnect,
    required super.child,
  });
  final HomedroidApi api;
  final ServerEntry server;
  final Future<void> Function({bool forget}) onDisconnect;

  static AppScope of(BuildContext context) =>
      context.dependOnInheritedWidgetOfExactType<AppScope>()!;

  @override
  bool updateShouldNotify(AppScope old) => api != old.api;
}

HomedroidApi apiOf(BuildContext context) => AppScope.of(context).api;

Color stateColor(BuildContext context, String? state) {
  final s = (state ?? '').toLowerCase();
  if (s == 'running' || s == 'ready' || s == 'routing' || s == 'granted' || s == 'up') {
    return const Color(0xFF5FD39A);
  }
  if (s.contains('fail') || s.contains('crash') || s == 'denied' || s == 'error') {
    return const Color(0xFFF2777A);
  }
  if (s.contains('start') || s.contains('backoff') || s.contains('wait') ||
      s.contains('pending') || s.contains('setup') || s.contains('install')) {
    return const Color(0xFFF2C46D);
  }
  return Theme.of(context).colorScheme.outline;
}

class StateDot extends StatelessWidget {
  const StateDot(this.state, {super.key, this.size = 9});
  final String? state;
  final double size;
  @override
  Widget build(BuildContext context) => Container(
        width: size,
        height: size,
        decoration: BoxDecoration(color: stateColor(context, state), shape: BoxShape.circle),
      );
}

class StatePill extends StatelessWidget {
  const StatePill(this.state, {super.key});
  final String state;
  @override
  Widget build(BuildContext context) {
    final c = stateColor(context, state);
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 3),
      decoration: BoxDecoration(
        color: c.withValues(alpha: 0.12),
        borderRadius: BorderRadius.circular(99),
      ),
      child: Row(mainAxisSize: MainAxisSize.min, children: [
        StateDot(state, size: 7),
        const SizedBox(width: 6),
        Text(state, style: TextStyle(color: c, fontSize: 12, fontWeight: FontWeight.w600)),
      ]),
    );
  }
}

/// A quiet, rounded surface that groups related rows.
class Panel extends StatelessWidget {
  const Panel({super.key, required this.child, this.padding = const EdgeInsets.all(16), this.onTap});
  final Widget child;
  final EdgeInsets padding;
  final VoidCallback? onTap;
  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    return Material(
      color: cs.surfaceContainer,
      borderRadius: BorderRadius.circular(18),
      clipBehavior: Clip.antiAlias,
      child: InkWell(onTap: onTap, child: Padding(padding: padding, child: child)),
    );
  }
}

class SectionTitle extends StatelessWidget {
  const SectionTitle(this.text, {super.key, this.trailing});
  final String text;
  final Widget? trailing;
  @override
  Widget build(BuildContext context) => Padding(
        padding: const EdgeInsets.fromLTRB(4, 22, 4, 10),
        child: Row(children: [
          Expanded(
            child: Text(text.toUpperCase(),
                style: Theme.of(context).textTheme.labelMedium?.copyWith(
                    letterSpacing: 1.4, color: Theme.of(context).colorScheme.outline)),
          ),
          ?trailing,
        ]),
      );
}

class KeyValue extends StatelessWidget {
  const KeyValue(this.label, this.value, {super.key, this.copy = false, this.mono = false});
  final String label;
  final String value;
  final bool copy;
  final bool mono;
  @override
  Widget build(BuildContext context) {
    final t = Theme.of(context).textTheme;
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 6),
      child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
        SizedBox(
            width: 118,
            child: Text(label, style: t.bodyMedium?.copyWith(color: Theme.of(context).colorScheme.outline))),
        Expanded(
          child: SelectableText(value,
              style: t.bodyMedium?.copyWith(fontFamily: mono ? 'monospace' : null)),
        ),
        if (copy)
          IconButton(
            visualDensity: VisualDensity.compact,
            icon: const Icon(Icons.copy_rounded, size: 18),
            tooltip: 'Copy',
            onPressed: () {
              Clipboard.setData(ClipboardData(text: value));
              toast(context, '$label copied');
            },
          ),
      ]),
    );
  }
}

void toast(BuildContext context, String text) {
  ScaffoldMessenger.of(context)
    ..hideCurrentSnackBar()
    ..showSnackBar(SnackBar(content: Text(text), behavior: SnackBarBehavior.floating));
}

/// Runs an action against the phone, showing what happened in a snackbar.
Future<T?> runAction<T>(BuildContext context, Future<T> Function() fn, {String? done}) async {
  try {
    final r = await fn();
    if (done != null && context.mounted) toast(context, done);
    return r;
  } on ApiException catch (e) {
    if (context.mounted) toast(context, e.message);
  } catch (e) {
    if (context.mounted) toast(context, 'Something went wrong: $e');
  }
  return null;
}

Future<bool> confirm(BuildContext context,
    {required String title, required String text, String action = 'Continue', bool danger = false}) async {
  final cs = Theme.of(context).colorScheme;
  final ok = await showDialog<bool>(
    context: context,
    builder: (c) => AlertDialog(
      title: Text(title),
      content: Text(text),
      actions: [
        TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('Cancel')),
        FilledButton(
          style: danger ? FilledButton.styleFrom(backgroundColor: cs.error, foregroundColor: cs.onError) : null,
          onPressed: () => Navigator.pop(c, true),
          child: Text(action),
        ),
      ],
    ),
  );
  return ok ?? false;
}

class ErrorView extends StatelessWidget {
  const ErrorView(this.error, {super.key, this.onRetry});
  final Object error;
  final VoidCallback? onRetry;
  @override
  Widget build(BuildContext context) => Center(
        child: Padding(
          padding: const EdgeInsets.all(32),
          child: Column(mainAxisSize: MainAxisSize.min, children: [
            Icon(Icons.cloud_off_rounded, size: 40, color: Theme.of(context).colorScheme.outline),
            const SizedBox(height: 14),
            Text('$error', textAlign: TextAlign.center),
            if (onRetry != null) ...[
              const SizedBox(height: 16),
              OutlinedButton(onPressed: onRetry, child: const Text('Try again')),
            ],
          ]),
        ),
      );
}

class EmptyView extends StatelessWidget {
  const EmptyView(this.icon, this.text, {super.key});
  final IconData icon;
  final String text;
  @override
  Widget build(BuildContext context) => Padding(
        padding: const EdgeInsets.symmetric(vertical: 48, horizontal: 24),
        child: Column(children: [
          Icon(icon, size: 36, color: Theme.of(context).colorScheme.outline),
          const SizedBox(height: 12),
          Text(text, textAlign: TextAlign.center, style: TextStyle(color: Theme.of(context).colorScheme.outline)),
        ]),
      );
}

String formatMb(num? mb) {
  if (mb == null) return '–';
  if (mb >= 1024) return '${(mb / 1024).toStringAsFixed(mb >= 10240 ? 0 : 1)} GB';
  return '${mb.round()} MB';
}

String formatBps(num? b) {
  if (b == null) return '–';
  if (b >= 1e6) return '${(b / 1e6).toStringAsFixed(1)} MB/s';
  if (b >= 1e3) return '${(b / 1e3).toStringAsFixed(0)} KB/s';
  return '${b.round()} B/s';
}

String formatUptime(num? s) {
  if (s == null) return '–';
  final d = Duration(seconds: s.toInt());
  if (d.inDays > 0) return '${d.inDays}d ${d.inHours % 24}h';
  if (d.inHours > 0) return '${d.inHours}h ${d.inMinutes % 60}m';
  return '${d.inMinutes}m';
}

String str(dynamic v, [String fallback = '']) => v == null ? fallback : '$v';
Map<String, dynamic> asMap(dynamic v) => v is Map ? Map<String, dynamic>.from(v) : <String, dynamic>{};
List<Map<String, dynamic>> asList(dynamic v) =>
    v is List ? v.whereType<Map>().map((e) => Map<String, dynamic>.from(e)).toList() : [];
