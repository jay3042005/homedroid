import 'dart:convert';

import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// A saved Homedroid phone. The password is kept in Android's encrypted storage.
class ServerEntry {
  ServerEntry({required this.name, required this.url});
  final String name;
  final String url;

  Map<String, dynamic> toJson() => {'name': name, 'url': url};
  static ServerEntry fromJson(Map<String, dynamic> j) =>
      ServerEntry(name: j['name'] as String? ?? '', url: j['url'] as String? ?? '');
}

class ServerStore {
  static const _listKey = 'servers';
  static const _lastKey = 'last_server';
  final _secure = const FlutterSecureStorage();

  Future<List<ServerEntry>> list() async {
    final p = await SharedPreferences.getInstance();
    final raw = p.getString(_listKey);
    if (raw == null) return [];
    try {
      return (jsonDecode(raw) as List)
          .map((e) => ServerEntry.fromJson(Map<String, dynamic>.from(e as Map)))
          .toList();
    } catch (_) {
      return [];
    }
  }

  Future<void> save(ServerEntry s, String password) async {
    final p = await SharedPreferences.getInstance();
    final all = (await list()).where((e) => e.url != s.url).toList()..insert(0, s);
    await p.setString(_listKey, jsonEncode(all.map((e) => e.toJson()).toList()));
    await p.setString(_lastKey, s.url);
    await _secure.write(key: 'pw:${s.url}', value: password);
  }

  Future<void> remove(String url) async {
    final p = await SharedPreferences.getInstance();
    final all = (await list()).where((e) => e.url != url).toList();
    await p.setString(_listKey, jsonEncode(all.map((e) => e.toJson()).toList()));
    if (p.getString(_lastKey) == url) await p.remove(_lastKey);
    await _secure.delete(key: 'pw:$url');
  }

  Future<String?> password(String url) => _secure.read(key: 'pw:$url');

  Future<String?> lastUrl() async =>
      (await SharedPreferences.getInstance()).getString(_lastKey);

  Future<void> setLast(String? url) async {
    final p = await SharedPreferences.getInstance();
    if (url == null) {
      await p.remove(_lastKey);
    } else {
      await p.setString(_lastKey, url);
    }
  }
}
