import 'package:material_ui/material_ui.dart';

import 'api.dart';
import 'screens/connect.dart';
import 'screens/home.dart';
import 'store.dart';
import 'widgets.dart';

void main() => runApp(const HomedroidManagerApp());

ThemeData buildTheme(Brightness b) {
  final dark = b == Brightness.dark;
  final cs = ColorScheme.fromSeed(
    seedColor: const Color(0xFF7FB8A4),
    brightness: b,
    surface: dark ? const Color(0xFF0E1113) : const Color(0xFFF7F8F7),
  );
  final base = ThemeData(colorScheme: cs, useMaterial3: true, brightness: b);
  return base.copyWith(
    scaffoldBackgroundColor: cs.surface,
    appBarTheme: AppBarTheme(
      backgroundColor: cs.surface,
      surfaceTintColor: Colors.transparent,
      centerTitle: false,
      titleTextStyle: base.textTheme.headlineSmall?.copyWith(
          fontWeight: FontWeight.w600, letterSpacing: -0.4, color: cs.onSurface),
    ),
    navigationBarTheme: NavigationBarThemeData(
      backgroundColor: dark ? const Color(0xFF14181A) : cs.surfaceContainer,
      indicatorColor: cs.primary.withValues(alpha: 0.18),
      labelTextStyle: WidgetStatePropertyAll(base.textTheme.labelSmall),
    ),
    inputDecorationTheme: InputDecorationTheme(
      filled: true,
      fillColor: cs.surfaceContainerHigh,
      border: OutlineInputBorder(borderRadius: BorderRadius.circular(14), borderSide: BorderSide.none),
    ),
    snackBarTheme: const SnackBarThemeData(behavior: SnackBarBehavior.floating),
  );
}

class HomedroidManagerApp extends StatefulWidget {
  const HomedroidManagerApp({super.key});
  @override
  State<HomedroidManagerApp> createState() => _HomedroidManagerAppState();
}

class _HomedroidManagerAppState extends State<HomedroidManagerApp> {
  final store = ServerStore();
  HomedroidApi? api;
  ServerEntry? server;
  bool booting = true;

  @override
  void initState() {
    super.initState();
    _resume();
  }

  /// Reconnects to the phone used last time, if its password is still saved.
  Future<void> _resume() async {
    try {
      final last = await store.lastUrl();
      if (last != null) {
        final entry = (await store.list()).where((e) => e.url == last).firstOrNull;
        final pw = await store.password(last);
        if (entry != null && pw != null) {
          final a = HomedroidApi(baseUrl: entry.url, password: pw);
          try {
            await a.login();
            api = a;
            server = entry;
          } catch (_) {
            a.close();
          }
        }
      }
    } catch (_) {}
    if (mounted) setState(() => booting = false);
  }

  void _connected(HomedroidApi a, ServerEntry s) => setState(() {
        api = a;
        server = s;
      });

  Future<void> _disconnect({bool forget = false}) async {
    final a = api, s = server;
    setState(() {
      api = null;
      server = null;
    });
    await a?.logout();
    a?.close();
    if (s != null) {
      if (forget) {
        await store.remove(s.url);
      } else {
        await store.setLast(null);
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    Widget home;
    if (booting) {
      home = const Scaffold(body: Center(child: CircularProgressIndicator()));
    } else if (api == null || server == null) {
      home = ConnectScreen(store: store, onConnected: _connected);
    } else {
      home = AppScope(
        api: api!,
        server: server!,
        onDisconnect: _disconnect,
        child: HomeShell(key: ValueKey(server!.url)),
      );
    }
    return MaterialApp(
      title: 'Homedroid Manager',
      debugShowCheckedModeBanner: false,
      theme: buildTheme(Brightness.light),
      darkTheme: buildTheme(Brightness.dark),
      themeMode: ThemeMode.dark,
      home: home,
    );
  }
}
