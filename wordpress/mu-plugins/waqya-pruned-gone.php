<?php
/**
 * Plugin Name: Waqya – 410 for pruned posts
 * Description: Posts unpublished in the archive prune (meta _waqya_pruned) answer 410 Gone instead of 404.
 */

if (!defined('ABSPATH')) {
    exit;
}

add_action('template_redirect', function () {
    if (!is_404()) {
        return;
    }
    $path = trim((string) parse_url($_SERVER['REQUEST_URI'] ?? '', PHP_URL_PATH), '/');
    if ($path === '' || strpos($path, '/') !== false) {
        return;
    }
    global $wpdb;
    $pruned = $wpdb->get_var($wpdb->prepare(
        "SELECT p.ID FROM {$wpdb->posts} p
         JOIN {$wpdb->postmeta} m ON m.post_id = p.ID AND m.meta_key = '_waqya_pruned'
         WHERE p.post_name = %s AND p.post_type = 'post' AND p.post_status = 'draft' LIMIT 1",
        sanitize_title($path)
    ));
    if ($pruned) {
        status_header(410);
        header('X-Robots-Tag: noindex');
    }
}, 1);
