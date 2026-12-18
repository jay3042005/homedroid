import 'dart:async';

import 'package:material_ui/material_ui.dart';

import 'widgets.dart';

/// Loads data from the phone when shown, then again every [interval] while visible.
mixin Polling<W extends StatefulWidget, T> on State<W> {
  T? data;
  Object? error;
  bool loading = true;
  Timer? _timer;
  bool _inFlight = false;

  Duration get interval => const Duration(seconds: 5);
  Future<T> fetch();

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addPostFrameCallback((_) {
      reload();
      if (interval > Duration.zero) {
        _timer = Timer.periodic(interval, (_) => reload(quiet: true));
      }
    });
  }

  @override
  void dispose() {
    _timer?.cancel();
    super.dispose();
  }

  Future<void> reload({bool quiet = false}) async {
    if (_inFlight) return;
    _inFlight = true;
    if (!quiet && data == null && mounted) setState(() => loading = true);
    try {
      final v = await fetch();
      if (mounted) {
        setState(() {
          data = v;
          error = null;
          loading = false;
        });
      }
    } catch (e) {
      if (mounted) {
        setState(() {
          error = e;
          loading = false;
        });
      }
    } finally {
      _inFlight = false;
    }
  }

  /// The usual body: a spinner first, an error with a retry, or [builder] with the data.
  Widget pollBody(Widget Function(T data) builder) {
    if (data == null && loading) return const Center(child: CircularProgressIndicator());
    if (data == null) return ErrorView(error ?? 'No data', onRetry: reload);
    return RefreshIndicator(onRefresh: reload, child: builder(data as T));
  }
}
