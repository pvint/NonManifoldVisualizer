// Stand-in for the Slic3r::log_detail part of BambuStudio src/libslic3r/Log.cpp, which MeshDiagnostics.cpp
// logs through. The real Log.cpp drags in LogSink.cpp (HTTP upload, OpenSSL, slic3r/Utils), so this copy
// keeps only what the logging macros need and hands records to the Boost.Log trivial logger that main.cpp
// filters. No field masking: nothing here is uploaded.

// Must come before Log.hpp, which takes over the include guard of <boost/log/trivial.hpp>.
#include <boost/log/trivial.hpp>

#include <libslic3r/Log.hpp>

namespace Slic3r::log_detail {

namespace {
const char *file_basename(const char *path)
{
    const char *name = path;
    for (const char *p = path; *p != '\0'; ++p)
        if (*p == '/' || *p == '\\')
            name = p + 1;
    return name;
}
} // namespace

std::string format_kv(std::string_view key, const std::string &value)
{
    std::string out(key);
    out += '=';
    out += value;
    out += ' ';
    return out;
}

void write_failed(std::ostream &os) noexcept
{
    try {
        os << "<value not logged>";
    } catch (...) {
    }
}

std::string kv_failed(std::string_view key) noexcept
{
    try {
        return std::string(key) + "=<value not logged> ";
    } catch (...) {
        return std::string();
    }
}

// Same threshold as the filter main.cpp sets, so filtered records are not even formatted.
bool log_enabled(LogLevel level) { return level >= LogLevel::warning; }

LogStream::LogStream(LogLevel level, const char *file, int line, const char *func) : m_level(level)
{
    try {
        m_buf.setf(std::ios_base::boolalpha);
        m_buf << '[' << file_basename(file) << ':' << line << ' ' << func << "] ";
    } catch (...) {
    }
}

LogStream &LogStream::operator<<(std::ostream &(*manip)(std::ostream &))
{
    m_buf << manip;
    return *this;
}

LogStream::~LogStream()
{
    try {
        std::string message = m_buf.str();
        while (!message.empty() && (message.back() == '\n' || message.back() == '\r'))
            message.pop_back();
        BOOST_LOG_STREAM_WITH_PARAMS(::boost::log::trivial::logger::get(),
                                     (::boost::log::keywords::severity = static_cast<boost::log::trivial::severity_level>(m_level)))
            << message;
    } catch (...) {
    }
}

} // namespace Slic3r::log_detail
