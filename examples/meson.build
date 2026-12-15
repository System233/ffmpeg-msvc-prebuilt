project('ffmeta', 'c')

# Find FFmpeg via CMake:
#   meson setup build -Dcmake_prefix_path=<prefix>

ffmpeg_dep = dependency('FFmpeg', method: 'cmake',
    modules: ['FFmpeg::avformat', 'FFmpeg::avcodec', 'FFmpeg::avutil'])

executable('ffmeta', 'main.c',
    dependencies: ffmpeg_dep,
    install: true)
